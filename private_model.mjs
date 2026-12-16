// One provider request per review. New interactive sessions use Pi's own provider.
// Keep this entry point for running legacy panes until their original process exits.
import { pathToFileURL } from 'node:url';
import { join } from 'node:path';
import { once } from 'node:events';
import {quotaRefusal} from './quota_error.mjs';
import {runtimeFor} from './account_runtime.mjs';

async function run() {
    let raw = '';
    for await (const chunk of process.stdin.setEncoding('utf8')) raw += chunk;
    const {id, context, reasoning, provider='openai-codex', check} = JSON.parse(raw);
    const runtime = await runtimeFor(process.argv[2],process.argv[3],process.argv[4]);
    const {getSupportedThinkingLevels} = await import(pathToFileURL(join(process.argv[2], 'node_modules/@earendil-works/pi-ai/dist/compat.js')));
    const model = runtime.getModel(provider, id);
    const valid = !!model && runtime.hasConfiguredAuth(provider) && getSupportedThinkingLevels(model).includes(reasoning);
    if (check) { console.log(JSON.stringify(valid)); return; }
    if (!valid) throw new Error('model');
    for await (const event of runtime.streamSimple(model, context, {reasoning, maxRetries: 0})) {
        // Upstream error details can contain account information.
        if (event.type === 'error' && quotaRefusal(event.error)) {
            console.log(JSON.stringify({type:'quota'}));
            return;
        }
        if (event.type === 'error') throw new Error('model');
        if (!process.stdout.write(JSON.stringify(event) + '\n')) await once(process.stdout, 'drain');
    }
}
run().catch(() => { process.exitCode = 1; });
