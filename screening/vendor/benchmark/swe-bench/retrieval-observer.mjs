import { writeFileSync } from 'node:fs';
import { dirname, resolve } from 'node:path';
import { pathToFileURL } from 'node:url';

const tools = new Set(['search_code', 'search_project_context']);
const statuses = new Set(['complete', 'delivered', 'partial', 'empty', 'budget_limited']);

// Observe the local agent's OpenAI-compatible exchange, not its implementation.
// Keep only correlation state and approved metadata, never message content.
function createRetrievalObserver({ processEngine, write, countTokens }) {
    const calls = new Map();
    let ambiguous = false;

    return {
        assistant(message) {
            for (const call of message?.tool_calls ?? []) {
                const tool = call.function?.name;
                if (!tools.has(tool)) continue;
                if (typeof call.id !== 'string' || !call.id) {
                    ambiguous = true;
                    continue;
                }
                let v1 = null;
                if (tool === 'search_code') {
                    try {
                        const override = JSON.parse(call.function.arguments ?? '{}')?.engine;
                        if (override === 'v1') v1 = 'explicit_v1';
                        else if (override == null && processEngine === 'v1') v1 = 'process_v1';
                    } catch {
                        // A malformed argument is not a positive engine receipt.
                    }
                }
                const previous = calls.get(call.id);
                if (previous) {
                    // Conversation history is replayed on later requests.
                    if (previous.tool !== tool || previous.v1 !== v1) ambiguous = true;
                    continue;
                }
                calls.set(call.id, { call: calls.size + 1, tool, v1, engine: v1 ? 'v1' : null, observed: false });
            }
        },
        request(messages) {
            for (const message of messages ?? []) {
                if (message.role !== 'tool') continue;
                const call = calls.get(message.tool_call_id);
                if (!call || call.observed) continue;
                const row = { call: call.call, tool: call.tool, engine: call.engine,
                    route: null, snapshot: null, status: call.v1 ?? 'unverified', evidenceTokens: null };
                if (typeof message.content === 'string' && message.content.length <= 65536) {
                    try {
                        const result = JSON.parse(message.content);
                        if (result?.engine === 'v2' && result.source === 'working-files'
                            && ['code', 'text'].includes(result.route)
                            && /^[a-f0-9]{40}$|^[a-f0-9]{64}$/.test(result.snapshot)
                            && statuses.has(result.status) && call.engine !== 'v1') {
                            Object.assign(row, { engine: 'v2', route: result.route,
                                snapshot: result.snapshot, status: result.status,
                                evidenceTokens: countTokens(message.content) });
                        }
                    } catch {
                        // Legacy output and error text are intentionally not recorded.
                    }
                }
                write(row);
                call.engine = row.engine;
                call.observed = true;
            }
        },
        finish(completed) {
            for (const call of calls.values()) {
                if (!call.observed) write({ call: call.call, tool: call.tool,
                    engine: call.engine, route: null, snapshot: null,
                    status: call.v1 ?? 'receipt_missing', evidenceTokens: null });
            }
            const observed = [...calls.values()];
            const status = observed.some(call => call.engine === 'v1') ? 'v1_override_or_default'
                : !completed || ambiguous ? 'observation_incomplete'
                : !observed.length ? 'not_invoked'
                : observed.every(call => call.observed && call.engine === 'v2') ? 'v2_observed'
                : 'retrieval_unverified';
            write({ status });
        },
    };
}

const destination = process.env.BENCHMARK_RETRIEVAL_RECEIPT;
if (destination) {
    const rows = [];
    let sawGateway = false;
    let observationFailed = false;
    let tokenizer;
    let countTokens = () => null;
    try {
        const modulePath = resolve(dirname(process.argv[1]), '../context/v2/node/tokenizer.mjs');
        const { PinnedWordPiece } = await import(pathToFileURL(modulePath));
        countTokens = text => (tokenizer ??= new PinnedWordPiece()).count(text);
    } catch {
        // A receipt can still identify the engine without a tokenizer count.
    }
    const observer = createRetrievalObserver({ processEngine: process.env.BAHULAM_SEARCH_ENGINE,
        write: row => rows.push(row), countTokens });
    const gateway = 'https://gateway.bahulam.ai/v1/chat/completions';
    const fetch = globalThis.fetch;
    globalThis.fetch = function (...args) {
        const [url, options] = args;
        if (url === gateway && options?.method === 'POST') {
            try {
                const messages = JSON.parse(options.body).messages;
                if (!Array.isArray(messages)) throw new Error('Invalid message history');
                for (const message of messages) {
                    if (message.role === 'assistant') observer.assistant(message);
                }
                observer.request(messages);
                sawGateway = true;
            } catch {
                observationFailed = true;
            }
        }
        return Reflect.apply(fetch, this, args);
    };
    process.once('exit', code => {
        try {
            observer.finish(code === 0 && sawGateway && !observationFailed);
            const summary = rows.pop();
            rows.sort((a, b) => a.call - b.call);
            rows.push(summary);
            writeFileSync(destination, JSON.stringify(rows), { mode: 0o600, flag: 'wx' });
        } catch {
            // Missing metadata is unverified; it must not change the CLI exit.
        }
    });
}
