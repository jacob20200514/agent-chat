"""Bounded local transcription for browser recordings and Telegram voice messages. No agent or network API."""
import json
import os
from pathlib import Path
import shutil
import signal
import subprocess
import tempfile
import time
import wave

MAX_BYTES = 8 * 1024 * 1024
SAMPLE_RATE = 16000
UPLOAD_TIMEOUT = 30
TRANSCRIBE_TIMEOUT = 45
# Recordings have no length limit, so the deadline grows with the decoded audio. Measured on this Mac: an 8-minute
# recording took 44 s (2026-12-09); half a second per second of audio leaves room for a busy machine.
TIMEOUT_PER_AUDIO_SECOND = 0.5


class VoiceError(Exception):
    def __init__(self, status, code, message):
        super().__init__(message)
        self.status, self.code = status, code


def configuration(data):
    try:
        config = json.loads((data / 'transcription.json').read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return None
    if not isinstance(config, dict):
        return None
    command = config.get('command')
    ffmpeg = config.get('ffmpeg', shutil.which('ffmpeg'))
    if (not isinstance(command, list) or not command
            or not all(isinstance(arg, str) and '\0' not in arg for arg in command)
            or not all(isinstance(path, str) and '\0' not in path and Path(path).is_absolute()
                       and Path(path).is_file() and os.access(path, os.X_OK) for path in (command[0], ffmpeg))):
        return None
    return ffmpeg, command


def container(data):
    if data[4:8] == b'ftyp':
        return 'mov'
    if data.startswith(b'\x1a\x45\xdf\xa3') and b'\x42\x82\x84webm' in data[:4096]:
        return 'matroska'
    if data.startswith(b'OggS'):
        return 'ogg'  # Telegram voice messages: Opus in Ogg
    raise VoiceError(415, 'VOICE_FORMAT', '这段录音格式不受支持，请使用 Safari 或 Chrome 重新录制。')


def run(argv, deadline):
    with subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                          start_new_session=True) as child:
        try:
            stdout, _ = child.communicate(timeout=max(0, deadline - time.monotonic()))
        except subprocess.TimeoutExpired:
            try:
                os.killpg(child.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            child.communicate()
            raise VoiceError(504, 'VOICE_TIMEOUT', '转写超时，请试一段更短的录音。') from None
        return child.returncode, stdout


def transcribe(data, config):
    fmt = container(data)
    ffmpeg, command = config
    deadline = time.monotonic() + TRANSCRIBE_TIMEOUT
    with tempfile.TemporaryDirectory(prefix='agent-chat-voice-') as directory:
        source = Path(directory) / 'recording'
        wav = Path(directory) / 'speech.wav'
        source.write_bytes(data)
        # The decoded audio, not a container's (possibly missing or forged) duration, sets the deadline.
        demuxer_args = ['-enable_drefs', '0'] if fmt == 'mov' else []
        rc, _ = run([ffmpeg, '-nostdin', '-loglevel', 'error', '-xerror', '-protocol_whitelist', 'file',
                     '-f', fmt, *demuxer_args, '-threads', '1', '-i', str(source), '-map', '0:a:0',
                     '-ac', '1', '-ar', str(SAMPLE_RATE), '-c:a', 'pcm_s16le', str(wav)], deadline)
        if rc:
            raise VoiceError(422, 'VOICE_DECODE', '无法读取这段录音，请重新录制。')
        with wave.open(str(wav), 'rb') as audio:
            frames = audio.getnframes()
        if not frames:
            raise VoiceError(422, 'VOICE_EMPTY', '没有听到语音，请重新录制。')
        deadline = time.monotonic() + TRANSCRIBE_TIMEOUT + frames / SAMPLE_RATE * TIMEOUT_PER_AUDIO_SECOND
        rc, stdout = run([*command, str(wav)], deadline)
        if rc:
            raise VoiceError(503, 'VOICE_ENGINE', '本地转写暂不可用，请稍后重试或直接打字。')
        text = stdout.decode('utf-8').strip()
        if not text:
            raise VoiceError(422, 'VOICE_EMPTY', '没有听到语音，请重新录制。')
        return text
