// Tell Agents Chat which transcript belongs to this pane, including after /new or /resume.
import type { ExtensionAPI } from '@earendil-works/pi-coding-agent';

export default function (pi: ExtensionAPI) {
    const pane = process.env.TMUX_PANE;
    // The private extension installs the same status hooks via its pane host.
    if (!pane || !process.env.TMUX || process.env.AB_SOCKET) return;
    installStatus(pi, async (option, value) => {
        await pi.exec('tmux', ['set-option', '-pq', '-t', pane, '--', option, value]);
    });
}

export function installStatus(pi: ExtensionAPI, set: (option: string, value: string) => Promise<void>) {
    const active = new Map<string, string>(), done = new Set<string>();
    let started = 0, failed = 0, overflow = false;
    const publish = async () => {
        const kind = Array.from(active.values()).pop() ?? 'tool';
        const value = started && !overflow ? [kind, active.size, done.size, failed, started].join(':') : '';
        await set('@agent-chat-pi-activity', value);
    };
    const reset = async (at = 0) => {
        started = at; failed = 0; overflow = false;
        active.clear(); done.clear();
        await publish();
    };
    pi.on('session_start', async (_event, ctx) => {
        await reset();
        await set('@agent-chat-pi-id', ctx.sessionManager.getSessionId());
        await set('@agent-chat-pi-cwd', ctx.sessionManager.getCwd());
        await set('@agent-chat-pi-leaf', ctx.sessionManager.getLeafId() ?? '');
        await set('@agent-chat-pi-busy', 'idle');
        await set('@agent-chat-pi-provider', ctx.model?.provider ?? '-');
        await set('@agent-chat-pi-session', ctx.sessionManager.getSessionFile() ?? '');
        await set('@agent-chat-pi-request', '');
    });
    pi.on('model_select', async ({ model }, ctx) => {
        await set('@agent-chat-pi-provider', model.provider);
        await set('@agent-chat-pi-leaf', ctx.sessionManager.getLeafId() ?? '');
    });
    pi.on('agent_start', async () => {
        await reset(Date.now());
        await set('@agent-chat-pi-busy', 'busy');
    });
    pi.on('tool_execution_start', async ({toolCallId: id, toolName}) => {
        if (!started || overflow || !id || active.has(id) || done.has(id)) return;
        if (done.size + active.size >= 1024) overflow = true;
        else {
            const kinds = new Map([['read','read'], ['edit','edit'], ['write','edit'], ['bash','run'],
                                   ['grep','search'], ['find','search'], ['ls','search']]);
            active.set(id, kinds.get(toolName) ?? 'tool');
        }
        await publish();
    });
    pi.on('tool_execution_end', async ({toolCallId: id, isError}) => {
        if (!started || overflow || !active.delete(id)) return;
        done.add(id);
        if (isError) failed++;
        await publish();
    });
    pi.on('agent_end', async (_event, ctx) => {
        await reset();
        await set('@agent-chat-pi-leaf', ctx.sessionManager.getLeafId() ?? '');
        await set('@agent-chat-pi-busy', 'idle');
    });
    pi.on('session_compact', async (_event, ctx) => {
        await set('@agent-chat-pi-leaf', ctx.sessionManager.getLeafId() ?? '');
    });
    pi.on('session_shutdown', async () => {
        await reset();
        await set('@agent-chat-pi-id', '');
        await set('@agent-chat-pi-cwd', '');
        await set('@agent-chat-pi-leaf', '');
        await set('@agent-chat-pi-busy', '');
        await set('@agent-chat-pi-provider', '-');
        await set('@agent-chat-pi-session', '');
        await set('@agent-chat-pi-request', '');
    });
    pi.on('message_start', async ({ message }) => {
        if (message.role !== 'user') return;
        const text = typeof message.content === 'string' ? message.content : message.content
            .map((part) => part.type === 'text' ? part.text : '').join(' ');
        // On the first turn Pi may not create the transcript until the assistant responds.
        await set('@agent-chat-pi-request', text.replace(/\s+/g, ' ').trim().slice(0, 120));
    });
}
