// Synthetic grants are constructed in memory only. The transport receives no usable credential.
import {spawn} from 'node:child_process';
import {createInterface} from 'node:readline';
import {appendFileSync} from 'node:fs';
import {join} from 'node:path';
import assert from 'node:assert/strict';

export function personal() {
    const owner='workspaceA';
    const claims={'https://api.openai.com/auth':{chatgpt_account_id:owner,chatgpt_user_id:'userA'}};
    return {type:'oauth',accountId:owner,access:'.'+Buffer.from(JSON.stringify(claims)).toString('base64url')+'.',
            refresh:'fixture',expires:Date.now()+3600000};
}

export function transport(base,ai) {
    function streamSimple(model,context,options) {
        const claims=JSON.parse(Buffer.from(options.apiKey.split('.')[1],'base64url'))['https://api.openai.com/auth'];
        const slot=claims.chatgpt_user_id.at(-1);
        const stream=ai.createAssistantMessageEventStream();
        (async()=>{
            const body=await options.onPayload({previous_response_id:'old',input:[{type:'reasoning'},
                {type:'item_reference',id:'x'},{id:'msg',type:'message',role:'user'}]},model);
            assert.deepEqual(body,{input:[{type:'message',role:'user'}]});
            appendFileSync(join(process.env.HOME,'proof'),slot+'\n');
            const child=spawn(process.env.TEST_PYTHON,['-I','-B',process.env.TEST_PROVIDER]);
            child.stdin.end(JSON.stringify({id:model.id,context}));
            createInterface({input:child.stdout}).on('line',line=>stream.push(JSON.parse(line)));
            child.on('close',code=>{assert.equal(code,0);stream.end();});
        })().catch(()=>{console.error('fixture transport failed');process.exit(2);});
        return stream;
    }
    return {...base,streamSimple,stream:streamSimple,auth:{oauth:{...base.auth.oauth,async refresh(v) {
        appendFileSync(join(process.env.HOME,'refresh-count'),'B\n');
        await new Promise(resolve=>setTimeout(resolve,100));
        return {...v,expires:Date.now()+3600000};
    }}}};
}
