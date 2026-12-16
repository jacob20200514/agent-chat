// Installed only in the fixture HOME. Production uses Pi's configured native provider.
import { spawn } from 'node:child_process';
import { createInterface } from 'node:readline';
import { createAssistantMessageEventStream } from '@earendil-works/pi-ai';
import type { ExtensionAPI } from '@earendil-works/pi-coding-agent';

export default function (pi: ExtensionAPI) {
    pi.registerProvider('openai-codex', {
        api: 'openai-codex-responses',
        apiKey: 'local-fixture',
        streamSimple(model, context) {
            const stream = createAssistantMessageEventStream();
            const child = spawn(process.env.TEST_PYTHON!, ['-I', '-B', process.env.TEST_PROVIDER!]);
            child.stdin.end(JSON.stringify({id: model.id, context}));
            createInterface({input: child.stdout}).on('line', line => stream.push(JSON.parse(line)));
            child.on('close', code => {
                if (code !== 0) throw new Error('fixture provider failed');
                stream.end();
            });
            return stream;
        }
    });
}
