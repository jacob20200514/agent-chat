// Pi's own InteractiveMode, native manager, extensions, trust UI and terminal. Only paired panes use this.
import {join} from 'node:path';
import {fileURLToPath,pathToFileURL} from 'node:url';
import {parseArgs} from 'node:util';
import {runtimeFor,checkProvider} from './account_runtime.mjs';
import {quotaRefusal} from './quota_error.mjs';

async function interactive(root,ref,python,args) {
    const load=name=>import(pathToFileURL(join(root,'dist',name)));
    const {values:flags}=parseArgs({args,options:Object.fromEntries(
        ['tui-mode','model','provider','thinking','session','session-dir','extension'].map(k=>[k,{type:'string'}]))});
    const sdk=await load('index.js');
    const {ProjectTrustStore,hasTrustRequiringProjectResources}=await load('core/trust-manager.js');
    const {resolveProjectTrusted}=await load('core/project-trust.js');
    const {createProjectTrustContext}=await load('cli/project-trust.js');
    const {builtInExtensions}=await load('extensions/index.js');
    const {applyHttpProxySettings,configureHttpDispatcher}=await load('core/http-dispatcher.js');
    const cwd=process.cwd(),agentDir=sdk.getAgentDir();
    const trustStore=new ProjectTrustStore(agentDir);
    const setup=async ({sessionManager,sessionStartEvent,projectTrustContext})=>{
        const requiresTrust=hasTrustRequiringProjectResources(cwd);
        const settingsManager=sdk.SettingsManager.create(cwd,agentDir,{projectTrusted:!requiresTrust && (trustStore.get(cwd)??true)});
        applyHttpProxySettings(settingsManager.getGlobalSettings().httpProxy);
        configureHttpDispatcher(settingsManager.getHttpIdleTimeoutMs());
        const modelRuntime=await runtimeFor(root,ref,python);
        const receipt=pi=>pi.on('message_end',({message})=>{
            if (message.role==='assistant' && quotaRefusal(message)) return {message:{...message,agentsbotAccount:ref}};
        });
        const services=await sdk.createAgentSessionServices({cwd,agentDir,modelRuntime,settingsManager,
            resourceLoaderOptions:{additionalExtensionPaths:flags.extension?[flags.extension]:[],extensionFactories:[...builtInExtensions,receipt]},
            resourceLoaderReloadOptions:requiresTrust?{resolveProjectTrust:({extensionsResult})=>resolveProjectTrusted({
                cwd,trustStore,extensionsResult,defaultProjectTrust:settingsManager.getDefaultProjectTrust(),
                projectTrustContext:projectTrustContext??createProjectTrustContext({
                    cwd,mode:'interactive',hasUI:true,settingsManager})})}:undefined});
        if (services.diagnostics.some(d=>d.type==='error') || services.resourceLoader.getExtensions().errors.length)
            throw new Error('extensions');
        checkProvider(modelRuntime);
        const model=(flags.provider && flags.model)?modelRuntime.getModel(flags.provider,flags.model):undefined;
        if (flags.provider && flags.model && !model) throw new Error('model');
        const sessionOpts={services,sessionManager,sessionStartEvent};
        if (model) sessionOpts.model=model;
        if (flags.thinking) sessionOpts.thinkingLevel=flags.thinking;
        const result=await sdk.createAgentSessionFromServices(sessionOpts);
        checkProvider(modelRuntime);
        if (model && (result.session.model?.id!==model.id || result.session.model.provider!==model.provider))
            throw new Error('selection');
        if (flags.thinking && result.session.thinkingLevel!==flags.thinking)
            throw new Error('selection');
        return {...result,services,diagnostics:services.diagnostics};
    };
    const dir=flags['session-dir'];
    const sessionManager=flags.session?sdk.SessionManager.open(flags.session,dir):sdk.SessionManager.create(cwd,dir);
    const runtime=await sdk.createAgentSessionRuntime(setup,{cwd,agentDir,sessionManager});
    sdk.initTheme(runtime.services.settingsManager.getTheme(),true);
    await new sdk.InteractiveMode(runtime,{tuiMode:flags['tui-mode']}).run();
}
if (process.argv[1]===fileURLToPath(import.meta.url)) {
    interactive(process.argv[2],process.argv[3],process.argv[4],process.argv.slice(5)).catch(()=>{
        console.error('私人 Pi 账号或终端未能核验，未使用其他登录。');
        process.exitCode=1;
    });
}
