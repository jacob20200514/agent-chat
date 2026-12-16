// Offline probe only. Never delegate to a built-in provider, even on failure.
import {appendFileSync, existsSync} from 'node:fs';
import {join} from 'node:path';
import {pathToFileURL} from 'node:url';
import assert from 'node:assert/strict';

const id = 'openai-codex', modelId = 'gpt-6.3-astra';
const load = name => import(pathToFileURL(join(process.env.PROBE_PI, name)));
const ai = 'node_modules/@earendil-works/pi-ai/dist/';
const record = line => appendFileSync(join(process.env.HOME,'events'), line+'\n');

async function fixture(expected) {
    assert(existsSync(join(process.env.HOME,'DISPOSABLE')));
    const {builtinProviders} = await load(ai+'providers/all.js');
    const {createAssistantMessageEventStream} = await load(ai+'index.js');
    const {getCurrentTools} = await load(ai+'utils/transcript.js');
    const base = builtinProviders().find(p => p.id===id);
    const stream = (model, context, options) => {
        const owner = options.headers?.['fixture-owner'];
        assert.equal(owner, expected);
        assert.equal(model.id, modelId);
        const history = JSON.stringify(context.messages);
        if (history.includes('OFFLINE-A')) record('prior-A');
        if (history.includes('MCP_SAMPLE_91')) record('mcp-result');
        const tools = getCurrentTools(context.messages).map(t=>t.name);
        if (tools.includes('read') && tools.includes('bash') && tools.includes('codemode')) record('native-tools');
        record('sent:'+owner);
        const output = createAssistantMessageEventStream();
        const message = {role:'assistant',content:[{type:'text',text:'OFFLINE-'+owner}],
            provider:id,api:model.api,model:model.id,stopReason:'stop',timestamp:Date.now(),
            usage:{input:2,output:1,cacheRead:0,cacheWrite:0,totalTokens:3,
                   cost:{input:0,output:0,cacheRead:0,cacheWrite:0,total:0}}};
        output.push({type:'start',partial:message});
        if (tools.includes('mcp__proof__sample') && history.includes('check-mcp') && !history.includes('MCP_SAMPLE_91')) {
            const call = {type:'toolCall',id:'test_mcp_call',name:'mcp__proof__sample',arguments:{}};
            message.content=[call];
            message.stopReason='toolUse';
            output.push({type:'toolcall_start',contentIndex:0,partial:message});
            output.push({type:'toolcall_delta',contentIndex:0,delta:'{}',partial:message});
            output.push({type:'toolcall_end',contentIndex:0,toolCall:call,partial:message});
        }
        output.push({type:'done',reason:message.stopReason,message});
        output.end();
        return output;
    };
    const check = value => {
        assert(!value.access && !value.refresh && ['A','B'].includes(value.fixture));
        if (value.fixture!==expected) {
            record('mismatch:'+value.fixture);
            throw new Error('offline identity mismatch');
        }
    };
    const oauth = {
        name:'Offline', isSubscription:true,
        async login() { throw new Error('offline'); },
        async refresh(value) {
            check(value);
            record('refresh:'+value.fixture);
            await new Promise(resolve=>setTimeout(resolve,75));
            return {...value,expires:Date.now()+3600000};
        },
        async toAuth(value) {
            check(value);
            return {headers:{'fixture-owner':value.fixture}};
        }
    };
    return {id,name:'Offline',getModels:base.getModels,baseUrl:'http://127.0.0.1:1',
            auth:{oauth},stream,streamSimple:stream};
}

export default async function register(pi) {
    pi.registerProvider(await fixture(process.env.PROBE_EXPECT));
    pi.on('session_start', () => {record('ready');});
}

async function memoryRuntime(slot) {
    const {ModelRuntime} = await load('dist/core/model-runtime.js');
    const {InMemoryCredentialStore} = await load(ai+'index.js');
    const credentials = new InMemoryCredentialStore();
    await credentials.modify(id,async()=>({type:'oauth',access:'',refresh:'',expires:0,fixture:slot}));
    const runtime = await ModelRuntime.create({credentials,allowModelNetwork:false});
    runtime.registerNativeProvider(await fixture(slot));
    await runtime.refresh({allowNetwork:false});
    return {runtime,credentials};
}

export async function probeSdk() {
    const check = async slot => {
        const {runtime,credentials} = await memoryRuntime(slot);
        const model = runtime.getModel(id,modelId);
        const request = () => runtime.completeSimple(model,
            {messages:[{role:'user',content:'fixture',timestamp:1}]},{reasoning:'low',maxRetries:0});
        const replies = await Promise.all([request(), request()]);
        for (const reply of replies) {
            assert.equal(reply.stopReason,'stop');
            assert.equal(reply.content[0].text,'OFFLINE-'+slot);
        }
        await credentials.delete(id);
        assert.equal((await request()).stopReason,'error');
        await runtime.settleCredentialWrites();
    };
    await Promise.all([check('A'),check('B')]);
}

// SDK comparison, not a replacement launcher. Only a fresh test project and mock identities.
export async function compareInteractive() {
    assert(existsSync(join(process.env.HOME,'DISPOSABLE')));
    const sdk = await load('dist/index.js');
    const cwd = process.cwd(), agentDir=sdk.getAgentDir();
    const setup = async ({sessionManager,sessionStartEvent}) => {
        const {runtime:modelRuntime} = await memoryRuntime('B');
        const settingsManager = sdk.SettingsManager.create(cwd,agentDir,{projectTrusted:false});
        const extensionFactories = [sdk.createCodemodeExtension({mode:'on'}),sdk.createToolSearchExtension(),
            sdk.createMcpExtension(), pi => pi.on('session_start', () => record('ready'))];
        const services = await sdk.createAgentSessionServices({cwd,agentDir,modelRuntime,settingsManager,
            resourceLoaderOptions:{extensionFactories}});
        assert(!services.diagnostics.some(d=>d.type==='error'));
        const result = await sdk.createAgentSessionFromServices({services,sessionManager,sessionStartEvent,
            model:modelRuntime.getModel(id,modelId),thinkingLevel:'low',tools:['+codemode','+tool_search']});
        assert.equal(result.session.model.id,modelId);
        assert.equal(result.session.thinkingLevel,'low');
        return {...result,services,diagnostics:services.diagnostics};
    };
    const runtime = await sdk.createAgentSessionRuntime(setup,{cwd,agentDir,
        sessionManager:sdk.SessionManager.open(join(process.env.HOME,'probe.jsonl'))});
    sdk.initTheme(runtime.services.settingsManager.getTheme(),true);
    await new sdk.InteractiveMode(runtime,{tuiMode:'regular'}).run();
}
