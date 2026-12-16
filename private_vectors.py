"""Local-only EmbeddingGemma, private socket. No agent CLI, API keys or external corpus."""
import array
import ctypes as ct
from ctypes.util import find_library
import functools
import hashlib
import heapq
import http.client
import json
import math
from pathlib import Path
import socket
import subprocess
import tempfile
import threading
import time

from private_memory import digest

MODEL = 'f470220f84b6235197541352d22f10bf00098a8242c18eaacea9c8a4add557bc'
BUILD = 'd707b6db4c1397a7383176fba12d339e5b33c7513669d74c8fbc2a76f6979a72'
DOC = 'title: none | text: '
QUESTION = 'task: search result | query: '
DIM = 768
SIGNATURE = digest([MODEL, BUILD, DOC, QUESTION, DIM, 'sentence-1296-64-v1-unit-f32le'])
FAILURES = (OSError, ValueError, KeyError, IndexError, TypeError, http.client.HTTPException)


def segments(text):
    start = 0
    while start < len(text):
        end = start + len(text[start:].encode()[:1296].decode(errors='ignore'))
        if end < len(text):
            cut = max(text.rfind(c, start+(end-start)//2, end) for c in '。！？；\n.')
            if cut >= 0:
                end = cut+1
        yield start, end, text[start:end]
        if end == len(text):
            break
        start = end-64


@functools.cache
def gemv():
    lib = find_library('Accelerate')
    if not lib:
        raise OSError('AccelerateUnavailable')
    f = ct.CDLL(lib).cblas_sgemv
    i, v, p = ct.c_int, ct.c_float, ct.POINTER(ct.c_float)
    f.argtypes = [i, i, i, i, v, p, i, p, i, v, p, i]
    f.restype = None
    return f


def scores(cursor, query):
    if len(query) != DIM:
        raise ValueError('QueryDimension')
    q = (ct.c_float*DIM).from_buffer(query)
    best = {}
    while rows := cursor.fetchmany(1024):
        if any(len(r[1]) != DIM*4 for r in rows):
            raise ValueError('EmbeddingDimension')
        n = len(rows)
        matrix = (ct.c_float*(DIM*n)).from_buffer_copy(b''.join(r[1] for r in rows))
        result = (ct.c_float*n)()
        gemv()(101, 111, n, DIM, 1, matrix, DIM, q, 1, 0, result, 1)
        for (ident, _), score in zip(rows, result):
            if not math.isfinite(score) or abs(score)>1.001:
                raise ValueError('EmbeddingScore')
            best[ident] = max(best.get(ident, -2), score)
    return heapq.nlargest(30, ((v, k) for k,v in best.items()))


class Vectors:
    def __init__(self, home):
        self.model = home/'.node-llama-cpp/models/hf_ggml-org_embeddinggemma-300M-Q8_0.gguf'
        self.server = home/'.openclaw/tools/llama.cpp/b10809/darwin-arm64/llama-server'
        self.lock = threading.RLock()
        self.process = self.tmp = None
        self.problem = None
        self.used = self.retry = 0
        self.cache = {}

    def close(self):
        with self.lock:
            if self.process and self.process.poll() is None:
                self.process.terminate()
                try:
                    self.process.wait(3)
                except subprocess.TimeoutExpired:
                    self.process.kill()
                    self.process.wait()
            self.process = None
            if self.tmp:
                self.tmp.cleanup()
                self.tmp = None

    def request(self, endpoint, body=None):
        conn = http.client.HTTPConnection('localhost')
        conn.sock = socket.socket(socket.AF_UNIX)
        try:
            conn.sock.settimeout(2)
            conn.sock.connect(self.address)
            conn.request('POST' if body else 'GET', endpoint, json.dumps(body).encode() if body else None,
                         headers={'Content-type':'application/json'})
            response = conn.getresponse()
            raw = response.read()
            if response.status == 503 and not body:
                return {}
            if response.status != 200:
                raise OSError('EmbeddingHTTP%d' % response.status)
            return json.loads(raw)
        finally:
            conn.close()

    def start(self):
        if self.process and self.process.poll() is None:
            return
        self.close()
        for path, sha in ((self.server, BUILD), (self.model, MODEL)):
            with path.open('rb') as f:
                if hashlib.file_digest(f, 'sha256').hexdigest() != sha:
                    raise ValueError('EmbeddingVersion')
        self.tmp = tempfile.TemporaryDirectory(prefix='abvec.', dir='/private/tmp')
        self.address = self.tmp.name+'/v.sock'
        self.process = subprocess.Popen([self.server, '--host', self.address, '-m', self.model, '-a', 'private',
            '--no-ui', '--embedding', '--parallel','1','-c','2048','-b','2048','-ub','2048',
            '-ngl','0','-t','2','-tb','2'], cwd=self.tmp.name,
            env={'HOME':self.tmp.name, 'PATH':'/usr/bin:/bin','LANG':'en_US.UTF-8'},
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        until = time.monotonic()+2
        while self.process.poll() is None and time.monotonic()<until:
            try:
                if self.request('/health').get('status') == 'ok':
                    return
            except (FileNotFoundError, ConnectionRefusedError):
                pass
            time.sleep(.04)
        raise OSError('EmbeddingStartup')

    def embed(self, prefix, texts):
        with self.lock:
            self.used = time.monotonic()
            if self.retry > self.used:
                raise OSError('EmbeddingBackoff')
            try:
                self.start()
                result = self.request('/v1/embeddings', dict(model='private', input=[prefix+t for t in texts]))
                rows = sorted(result['data'], key=lambda r:r['index'])
                if [r['index'] for r in rows] != list(range(len(texts))):
                    raise ValueError('EmbeddingBatch')
                vectors = [array.array('f', r['embedding']) for r in rows]
                if not all(len(v)==DIM and .99<sum(x*x for x in v)<1.01 for v in vectors):
                    raise ValueError('EmbeddingInvalid')
                self.problem = None
                return vectors
            except FAILURES as exc:
                self.problem = type(exc).__name__
                self.retry = time.monotonic()+30
                self.close()
                raise

    def question(self, q):
        tag = digest(q)
        with self.lock:
            if tag not in self.cache:
                value = self.embed(QUESTION, [q.encode()[:1500].decode(errors='ignore')])[0]
                if len(self.cache) >= 64:
                    self.cache.clear()
                self.cache[tag] = value
            return self.cache[tag]

    def step(self, index):
        if self.process and time.monotonic()-self.used>300:
            self.close()
        if self.retry>time.monotonic():
            return False
        with index.connection() as db:
            rows = db.execute('''select id,ref,revision,body from documents d where not exists
                (select 1 from embeddings where doc=d.id and signature=?)
                order by d.source='@memory' desc,at desc limit 12''', (SIGNATURE,)).fetchall()
        if not rows and not self.problem:
            return False
        pending = [(r, i, a, b, t) for r in rows for i,(a,b,t) in enumerate(segments(r['body']))]
        encoded = []
        try:
            if not pending:
                self.embed(QUESTION, ['索引连通检查'])
            while len(encoded) < len(pending):
                group, size = [], 0
                for item in pending[len(encoded):]:
                    size += len(item[-1].encode()) + 32
                    if size > 1800 or len(group)==12:
                        break
                    group.append(item[-1])
                encoded.extend(self.embed(DOC, group))
        except FAILURES:
            return False  # embed recorded the incident; polling owns the retry.
        with index.connection() as db, db:
            for (row, part, start, end, _), vec in zip(pending, encoded, strict=True):
                db.execute('''insert or replace into embeddings select id,?,?,?,?,? from documents
                    where id=? and ref=? and revision=?''', (SIGNATURE, part, start, end, vec.tobytes(),
                    row['id'], row['ref'], row['revision']))
        print('AgentsBot embeddings: success=%d' % len(encoded), flush=True)
        return len(rows)==12
