// Private request copies only. Keep Pi's read-on-demand format and all unrelated native skills.
import type { ExtensionAPI, ExtensionContext } from '@earendil-works/pi-coding-agent';
import { Type } from 'typebox';

type Asset = {id:string, name:string, description:string, path:string, scripts:string[]};
type Post = (path:string, data:unknown) => Promise<any>;
const xml = (s:string) => s.replaceAll('&','&amp;').replaceAll('<','&lt;').replaceAll('>','&gt;');

export function current(ctx: ExtensionContext) {
    const user = ctx.sessionManager.getBranch().findLast(e => e.type === 'message' && e.message.role === 'user');
    if (!user || user.type !== 'message' || user.message.role !== 'user') throw new Error('找不到本人本轮消息');
    return {native:ctx.sessionManager.getSessionId(), turn:user.id, at:user.timestamp,
        text:typeof user.message.content === 'string' ? user.message.content :
            user.message.content.filter(p => p.type === 'text').map(p => p.text).join('\n')};
}

function simpleScript(cmd:string, path:string) {
    // Only attribute a single direct interpreter invocation, never grep, echo, pipes or other shell text.
    if (/[;&|$<>|\x60\n()]/.test(cmd)) return false;
    const start = cmd.trim().replace(/^(?:\/[\w.-]+)*\/?(?:python3?|node|bash|sh|swift)\s+(?:-B\s+)?/, '');
    return [path, "'"+path+"'", '"'+path+'"'].some(p => start === p || start.startsWith(p+' '));
}

export function skillHooks(pi:ExtensionAPI, post:Post) {
    let assets:Asset[] = [];
    let loaded = '';
    const timers = new Map<string,number>();
    const originals = new Map<string,string>();
    pi.on('agent_start', () => { loaded = ''; timers.clear(); originals.clear(); });
    pi.on('tool_call', e => { timers.set(e.toolCallId,Date.now()); });
    pi.on('tool_result', async (e,ctx) => {
        const start = timers.get(e.toolCallId);
        timers.delete(e.toolCallId);
        if (!assets.length || !['read','bash','private_search','history_read'].includes(e.toolName)) return;
        const source = current(ctx);
        const {native,turn} = source;
        const input = e.input;
        const match = assets.find(a => {
            if (e.toolName==='read') return input.path===a.path;
            if (e.toolName==='bash') return a.scripts.some(p => simpleScript(String(input.command),p));
            return a.name==='experience-library' && loaded===native+':'+turn+':'+a.id &&
                (e.toolName==='private_search' ? ['knowledge','all'].includes(String(input.corpus ?? 'all'))
                    : String(input.ref).startsWith('kb:'));
        });
        if (!match) return;
        const kind = ({read:'read',bash:'script',private_search:'search',history_read:'source'} as Record<string,string>)[e.toolName];
        const ok = !e.isError && !(e.details as {lookupFailed?:boolean})?.lookupFailed;
        if (kind==='read' && ok) loaded = native+':'+turn+':'+match.id;
        const event = {vid:match.id, call:e.toolCallId, kind, ok, ms:Math.max(0,Date.now()-(start ?? Date.now()))};
        const result = await post('/skill',{...source,event});
        if (result.error) throw new Error(result.error);
    });
    pi.registerTool({
        name:'skill_source', label:'查找或按要求修改技能原件',
        description:'无 name 时列出可用原件，可按 query 查找。给 name 读取当前 SKILL.md、版本和真实位置。本人明确要求修改已有公共或 Pi 原生技能时，用 edits 精确更新原件，已读过则带返回的 base；保留版本、同步登记镜像并回读，不另建副本。只建议时不要传 edits，走 skill_propose。脚本、引用和新公共技能仍按公共库说明用原生工具维护，不能将私人信息写入公共方法。',
        parameters:Type.Object({name:Type.Optional(Type.String()),query:Type.Optional(Type.String()),
            base:Type.Optional(Type.String()),edits:Type.Optional(Type.Array(Type.Object({
                oldText:Type.String(),newText:Type.String()})))}),
        async execute(_id,request,_signal,_onUpdate,ctx) {
            const {native,turn} = current(ctx);
            const source = request.name && request.edits ? {base:originals.get(request.name),...request} : request;
            const result = await post('/skill',{native,turn,source});
            if (result.error) throw new Error(result.error);
            if (result.base) originals.set(result.name,result.base);
            return {content:[{type:'text',text:JSON.stringify(result)}],details:{}};
        }
    });
    const strings = Type.Array(Type.String());
    pi.registerTool({
        name:'skill_propose', label:'提议技能改进',
        description:'仅提交候选。新技能默认只在本话题使用；本人要求全局时 share=true。已有公共或原生技能可沿用原名，先用 skill_source 读取原件及 base；私人版本使用清单中路径的版本号。body 写输入、步骤、输出、核验，description 写适用与不适用。cases 至少一正一反，正例 must 为必须出现的短词，avoid 是禁用词。files 省略保留原文件。样例须可用合成材料无工具演练。不保存凭据、偏好或权限。待本人在 /skills 对照批准。',
        parameters:Type.Object({
            name:Type.String(),share:Type.Optional(Type.Boolean()),base:Type.Optional(Type.String()),reason:Type.String(),description:Type.String(),body:Type.String(),
            files:Type.Optional(Type.Array(Type.Object({path:Type.String(),text:Type.String()}))),
            cases:Type.Array(Type.Object({prompt:Type.String(),use:Type.Boolean(),must:strings,avoid:strings}))
        }),
        async execute(_id,spec,_signal,_onUpdate,ctx) {
            const result = await post('/skill',{...current(ctx),spec:{base:originals.get(spec.name),...spec}});
            if (result.error) throw new Error(result.error);
            return {content:[{type:'text',text:result.note}],details:{}};
        }
    });
    return (original:string, current:Asset[]) => {
        assets = current;
        const managed = new Set(['experience-library',...assets.map(s => s.name)]);
        const kept = original.replace(/  <skill>\n    <name>([^<]+)<\/name>[\s\S]*?<\/skill>\n/g,
            (block,name) => managed.has(name) ? '' : block);
        if (!assets.length) return kept;
        const extra = assets.map(s => '  <skill>\n    <name>'+s.name+'</name>\n    <description>'+xml(s.description)+
            '</description>\n    <location>'+xml(s.path)+'</location>\n  </skill>').join('\n');
        return kept.includes('</available_skills>') ? kept.replace('</available_skills>',()=>extra+'\n</available_skills>') :
            kept+'\n<available_skills>\n'+extra+'\n</available_skills>';
    };
}
