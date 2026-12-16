// Only an explicit provider refusal, never assistant text or an arbitrary HTTP 429.
export function quotaRefusal(message) {
    return message?.provider==='openai-codex' && message.stopReason==='error' &&
        !message.content?.some(item=>item.type==='toolCall') &&
        /^(?:Codex error: )?(?:The usage limit has been reached|You have hit your ChatGPT usage limit|usage_limit_reached)\b/i.test(message.errorMessage);
}
