// One immutable subscription reference per process. Pi owns OAuth refresh, including on compaction.
import {spawn} from 'node:child_process';
import {createHash} from 'node:crypto';
import {once} from 'node:events';
import {join} from 'node:path';
import {createInterface} from 'node:readline';
import {fileURLToPath,pathToFileURL} from 'node:url';
import {fstatSync} from 'node:fs';

const providerId='openai-codex';
const ai='node_modules/@earendil-works/pi-ai/dist/';
const load=(root,name)=>import(pathToFileURL(join(root,name)));
const helper=fileURLToPath(new URL('./account_login.py',import.meta.url));
const hash=s=>createHash('sha256').update(s).digest('hex');
function reject(){throw new Error('私人账号身份未通过核验，请检查登录。');}

export function verify(access,identity) {
    const parts=access?.split('.');
    if (parts?.length!==3) reject();
    let claims;
    try { claims=JSON.parse(Buffer.from(parts[1],'base64url').toString())['https://api.openai.com/auth']; }
    catch { reject(); } // JSON errors may echo a credential fragment into the native transcript.
    if (!claims?.chatgpt_account_id || !(claims.chatgpt_user_id || claims.user_id) ||
        hash(claims.chatgpt_account_id)!==identity.owner ||
        hash(claims.chatgpt_user_id || claims.user_id)!==identity.user) reject();
}

async function exchange(python,ref,op,fn) {
    const child=spawn(python,['-EB',helper,ref,op],{stdio:['ignore','ignore','ignore','pipe'],timeout:30000});
    const channel=child.stdio[3];
    const exit=once(child,'close');
    const reader=createInterface({input:channel});
    try {
        const {value}=await reader[Symbol.asyncIterator]().next();
        if (!value) reject();
        const current=JSON.parse(value);
        const next=fn && await fn(current);
        if (fn) channel.end(JSON.stringify(next??null)+'\n');
        if ((await exit)[0]!==0) reject();
        return next??current;
    } finally {
        reader.close();
        channel.destroy();
        if (child.exitCode===null) child.kill();
    }
}

export function isolatedStore(native,ref,request,check) {
    const local=ref.startsWith('B:');
    const validate=value=>{
        if (value?.type!=='oauth') reject();
        check(value);
        return value;
    };
    return {
        async list(opts) {
            const rows=(await native.list(opts)).filter(item=>item.providerId!==providerId);
            return [...rows,{providerId,type:'oauth'}];
        },
        async read(id,opts) {
            if (id!==providerId) return native.read(id,opts);
            return validate(local?await request('read'):await native.read(id,opts));
        },
        async modify(id,fn,opts) {
            if (id!==providerId) return native.modify(id,fn,opts);
            const mutate=async value=>{
                const next=await fn(validate(value));
                return next===undefined?undefined:validate(next);
            };
            return validate(local?await request('modify',mutate):await native.modify(id,mutate,opts));
        },
        delete(id,opts) {
            if (id===providerId) reject();
            return native.delete(id,opts);
        }
    };
}

// Never replay another workspace's server-side item identifiers or encrypted reasoning.
export function scopedPayload(payload) {
    const {previous_response_id,...body}=payload;
    if (!Array.isArray(body.input)) reject();
    body.input=body.input.filter(x=>!['item_reference','reasoning','compaction'].includes(x.type))
        .map(({id,...item})=>item);
    return body;
}

const paired=new WeakMap();
export function checkProvider(runtime) {
    const entry=paired.get(runtime);
    if (!entry) return;
    const live=runtime.getProvider(providerId);
    if (live?.stream!==entry.stream || live.streamSimple!==entry.streamSimple) reject();
}

export async function runtimeFor(root,ref,python) {
    const {ModelRuntime}=await load(root,'dist/core/model-runtime.js');
    if (!ref) return ModelRuntime.create({allowModelNetwork:false});
    if (!/^[AB]:[1-9][0-9]*$/.test(ref)) reject();
    const {AuthStorage}=await load(root,'dist/core/auth-storage.js');
    const {openaiCodexProvider}=await load(root,ai+'providers/openai-codex.js');
    const request=(op,fn)=>exchange(python,ref,op,fn);
    const identity=await request('inspect');
    const credentials=isolatedStore(AuthStorage.create(),ref,request,v=>{
        if (hash(v.accountId)!==identity.owner) reject();
        verify(v.access,identity);
    });
    await credentials.read(providerId);
    const runtime=await ModelRuntime.create({credentials,allowModelNetwork:false});
    const base=openaiCodexProvider();
    const guard=method=>(model,context,options)=>{
        checkProvider(runtime);
        verify(options.apiKey,identity);
        const sessionId=options.sessionId?hash(ref+':'+options.sessionId):undefined;
        const onPayload=async (payload,selection)=>{
            const current=await request('inspect');
            if (current.user!==identity.user || current.owner!==identity.owner) reject();
            const body=await options.onPayload?.(payload,selection)??payload;
            return scopedPayload(body);
        };
        return base[method](model,context,{...options,sessionId,onPayload});
    };
    const provider={...base,stream:guard('stream'),streamSimple:guard('streamSimple'),
        auth:{oauth:{...base.auth.oauth,login:reject}}};
    paired.set(runtime,provider);
    runtime.registerNativeProvider(provider);
    await runtime.refresh({allowNetwork:false});
    checkProvider(runtime);
    return runtime;
}

async function authorize(root) {
    if (!fstatSync(1).isFIFO() && !fstatSync(1).isSocket()) reject();
    const {openaiCodexOAuth}=await load(root,ai+'auth/oauth/openai-codex.js');
    const signal=AbortSignal.timeout(585000);
    const grant=await openaiCodexOAuth.login({
        signal,notify(event){
            if (event.type==='device_code' && event.verificationUri && event.userCode) {
                process.stdout.write(JSON.stringify({url:event.verificationUri,code:event.userCode})+'\n');
                return;
            }
            if (event.type==='auth_url' && event.url) {
                process.stdout.write(JSON.stringify({url:event.url})+'\n');
                return;
            }
            reject();
        },
        async prompt(p){
            if (p.type==='select') return 'device_code';
            return new Promise((_,fail)=>signal.addEventListener('abort',()=>fail(new Error('timeout')),{once:true}));
        }
    });
    process.stdout.write(JSON.stringify({grant})+'\n');
}
if (process.argv[1]===fileURLToPath(import.meta.url) && process.argv[3]==='login') {
    authorize(process.argv[2]).catch(()=>{process.exitCode=1;});
}
