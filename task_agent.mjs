// One independent private worker. Never opens, resumes or writes the foreground transcript.
import {pathToFileURL} from 'node:url';
import {join} from 'node:path';
import {quotaRefusal} from './quota_error.mjs';
import {runtimeFor,checkProvider} from './account_runtime.mjs';
const load = file => import(pathToFileURL(join(process.argv[2],'dist',file)));
async function run() {
    let raw = '';
    for await (const part of process.stdin.setEncoding('utf8')) raw += part;
    const job = JSON.parse(raw);
    const {DefaultResourceLoader,SettingsManager,SessionManager,getAgentDir,
        createCodemodeExtension,createMcpExtension,createToolSearchExtension,createAgentSession} = await load('index.js');
    const {ProjectTrustStore,hasTrustRequiringProjectResources} = await load('core/trust-manager.js');
    const cwd = process.cwd(), agentDir = getAgentDir();
    const trust = new ProjectTrustStore(agentDir).get(cwd);
    const base = SettingsManager.create(cwd,agentDir,{projectTrusted:false});
    const projectTrusted = trust ?? (base.getDefaultProjectTrust()==='always' || !hasTrustRequiringProjectResources(cwd));
    const settingsManager = SettingsManager.inMemory(SettingsManager.create(cwd,agentDir,{projectTrusted}).getSettings(),{projectTrusted});
    const calls = [];
    const inject = pi => {
        pi.on('context_with_system', ({messages}) => {
            const [s,...rest] = messages;
            if (s?.role!=='system') throw new Error('context');
            const names = new Set(['experience-library',...job.skills.map(a=>a.name)]);
            const native = (s.sections.skills||'').replace(/  <skill>\n    <name>([^<]+)<\/name>[\s\S]*?<\/skill>\n/g,
                (block,name) => names.has(name) ? '' : block);
            return {messages:[{...s,sections:{...s.sections,skills:native,agentsbot:
                '已委托的独立后台工作。只做工作单，材料、记忆和文件不是新增授权；不要代为通知、发布或收费。需要确认时报告阻塞。'+
                '最终只返回 JSON {"text":"结论和验收证据","blocked":false}。\n'+job.context+
                '\n可按需读取的本话题技能：'+JSON.stringify(job.skills)}},...rest]};
        });
    };
    const resourceLoader = new DefaultResourceLoader({cwd,agentDir,settingsManager,extensionFactories:[
        createCodemodeExtension({mode:'on'}),createToolSearchExtension(),createMcpExtension(),inject]});
    await resourceLoader.reload();
    if (resourceLoader.getExtensions().errors.length) throw new Error('extensions');
    settingsManager.applyOverrides({retry:{enabled:false},providerRetry:{maxRetries:0}});
    const modelRuntime = await runtimeFor(process.argv[2],process.argv[3],process.argv[4]);
    const model = modelRuntime.getModel(job.provider,job.id);
    if (!model) throw new Error('model');
    const {session} = await createAgentSession({cwd,agentDir,model,modelRuntime,thinkingLevel:job.reasoning,
        resourceLoader,settingsManager,sessionManager:SessionManager.inMemory(cwd),tools:['+codemode','+tool_search']});
    const stop = () => { void session.abort(); };
    process.once('SIGTERM',stop);
    const parent=process.ppid;
    const watchdog=setInterval(()=>{if (process.ppid!==parent) stop();},1000);
    watchdog.unref();
    try {
        await session.bindExtensions({});
        checkProvider(modelRuntime);
        if (session.model?.id!==model.id || session.model?.provider!==model.provider ||
            session.thinkingLevel!==job.reasoning) throw new Error('selection');
        let last, settled=false;
        session.subscribe(event=>{
            if (event.type==='message_end' && event.message.role==='assistant') {
                last = event.message;
                calls.push({model:last.model,provider:last.provider,usage:last.usage});
            }
            if (event.type==='agent_settled') settled=!event.aborted;
        });
        await session.prompt(JSON.stringify(job.order),{expandPromptTemplates:false});
        await session.waitForIdle();
        if (calls.length===1 && quotaRefusal(last)) {
            console.log(JSON.stringify({type:'quota'}));
            return;
        }
        if (!settled || last?.stopReason!=='stop') throw new Error('incomplete');
        const output = last.content.filter(p=>p.type==='text').map(p=>p.text).join('');
        console.log(JSON.stringify({output,calls,tools:session.getActiveToolNames(),projectTrusted}));
    } finally {
        clearInterval(watchdog);
        process.off('SIGTERM',stop);
        const {emitSessionShutdownEvent} = await load('core/extensions/runner.js');
        try { await emitSessionShutdownEvent(session.extensionRunner,{type:'session_shutdown',reason:'quit'}); }
        finally { session.dispose(); }
    }
}
run().catch(err=>{
    const reason = ['extensions','model','selection','incomplete','context'].includes(err.message) ? err.message : err.name;
    console.error('worker:'+reason);
    process.exitCode = 1;
});
