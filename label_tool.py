"""
"Print label" tool for AI assistants: a small MCP server (Streamable HTTP, JSON replies).

It listens on its own port so that it stays on the home network: the web UI's port is
published through a Cloudflare Tunnel without a sign-in, and this one must never be.
"""

import json
import logging
import os
import re
import socket
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from itertools import combinations

log = logging.getLogger('zebra.tool')

PRINTER = (os.environ.get('PRINTER_IP', '10.0.1.161'), int(os.environ.get('PRINTER_PORT', '9100')))
MCP_PORT = int(os.environ.get('MCP_PORT', '5556'))

W, H = 408, 203          # 2 x 1 in at 203 dpi
MAX_COPIES = 20
MIN_SIZE = 34            # smaller letters than this are hard to read from a step away
VERSIONS = ('2025-11-25', '2025-06-18', '2025-03-26', '2024-11-05')

# Letter widths of Liberation Sans Bold / Arial Bold, per 1000 units, for characters 32 to 126.
WIDTHS = [
    278, 333, 474, 556, 556, 889, 722, 238, 333, 333, 389, 584, 278, 333, 278, 278, 556, 556, 556, 556,
    556, 556, 556, 556, 556, 556, 333, 333, 584, 584, 584, 611, 975, 722, 722, 722, 722, 667, 611, 778,
    722, 278, 556, 722, 611, 833, 722, 778, 667, 778, 722, 667, 611, 722, 667, 944, 667, 667, 611, 333,
    278, 333, 584, 556, 333, 556, 611, 556, 611, 556, 333, 611, 611, 278, 278, 556, 278, 889, 611, 611,
    611, 611, 389, 556, 333, 611, 556, 778, 556, 556, 500, 389, 280, 389, 584]


class LabelError(Exception):
    """A problem to report in plain words. Nothing was printed unless the message says so."""


# ---------- layout ----------

def text_width(text):
    return sum(WIDTHS[ord(c) - 32] if 32 <= ord(c) < 127 else 722 for c in text) / 1000


def fit(text):
    """Break the text into up to 3 lines so that the letters come out as large as possible."""
    words, best, best_score = text.split(), None, 0
    for breaks in range(min(3, len(words))):
        for cut in combinations(range(1, len(words)), breaks):
            edges = [0, *cut, len(words)]
            lines = [' '.join(words[a:b]) for a, b in zip(edges, edges[1:])]
            widest = max(map(text_width, lines))
            size = min(120, int(376 / (widest * .86)), (190 - 6 * breaks) // (breaks + 1))
            # prefer to break after a comma, and to use fewer lines
            score = size * (1 - .08 * sum(', ' in line for line in lines)) - .01 * breaks
            if score > best_score:
                best, best_score = (size, lines), score
    return best


def make_zpl(text, copies=1):
    if not isinstance(text, str) or not text.strip():
        raise LabelError('The label text is empty.')
    text = ' '.join(text.split())
    if re.search(r'[\^~\\\x00-\x1f\x7f]', text):
        raise LabelError('The label text can\'t contain ^, ~ or \\.')
    if isinstance(copies, bool) or not isinstance(copies, int) or not 1 <= copies <= MAX_COPIES:
        raise LabelError(f'Copies must be a whole number from 1 to {MAX_COPIES}.')
    # Bounded before fit(), whose work grows with the square of the number of words.
    size, lines = fit(text) if len(text) <= 120 else (0, [])
    if size < MIN_SIZE:
        raise LabelError('The text is too long to read on a 2 x 1 inch label. Shorten it.')
    y = (H - (len(lines) * size + (len(lines) - 1) * 6)) // 2
    zpl = f'^XA^CI28^PW{W}^LL{H}^LH0,0'
    for line in lines:
        zpl += f'^FO0,{y}^A0N,{size},{size}^FB{W},1,0,C^FD{line}^FS'
        y += size + 6
    return zpl + f'^PQ{copies}^XZ', lines


# ---------- printer ----------

def connect():
    # The printer takes one connection at a time, so another print job can turn us away briefly.
    for attempt in range(4):
        try:
            return socket.create_connection(PRINTER, timeout=4)
        except OSError as e:
            error = e
            time.sleep(1)
    raise LabelError(f'The printer does not answer ({error}). Check that it is on and connected.')


def ask(sock, command, done):
    sock.sendall(command)
    sock.settimeout(4)
    reply = b''
    try:
        while not done(reply):
            chunk = sock.recv(1024)
            if not chunk:
                break
            reply += chunk
    except OSError:
        pass
    if not done(reply):
        raise LabelError('The printer is connected but did not report its status.')
    return reply.decode('ascii', 'replace')


def read_state(sock):
    """Return (problems, paused, labels printed over the printer's lifetime)."""
    rows = re.findall('\x02(.*?)\x03', ask(sock, b'~HS', lambda r: r.count(b'\x03') >= 3))
    count = ask(sock, b'! U1 getvar "odometer.total_label_count"\r\n', lambda r: r.count(b'"') >= 2)
    try:
        one, two = rows[0].split(','), rows[1].split(',')
        flags = [(one[1], 'it is out of labels'), (two[2], 'its lid is open'),
                 (two[3], 'it is out of ribbon'), (one[10], 'the print head is too cold'),
                 (one[11], 'the print head is too hot')]
        return [words for flag, words in flags if flag == '1'], one[2] == '1', int(re.sub(r'\D', '', count))
    except (IndexError, ValueError):
        raise LabelError('The printer sent a status that could not be read.')


def printer_status():
    with print_lock:
        with connect() as sock:
            problems, paused, count = read_state(sock)
    if problems:
        return f'The printer can\'t print: {" and ".join(problems)}.'
    return f'The printer is {"paused, and the next print resumes it" if paused else "ready"}. Labels printed so far: {count}.'


print_lock = threading.Lock()


def print_label(text, copies=1):
    zpl, lines = make_zpl(text, copies)
    with print_lock:
        with connect() as sock:
            problems, paused, before = read_state(sock)
            if problems:
                raise LabelError(f'Nothing was printed. The printer can\'t print: {" and ".join(problems)}.')
            sock.sendall((b'~PS' if paused else b'') + zpl.encode('utf-8'))
            log.info('Sent %s x%d', lines, copies)
            deadline = time.monotonic() + 10 + 2 * copies
            done = 0
            problems = []
            while time.monotonic() < deadline:
                time.sleep(.4)
                try:
                    problems, _, count = read_state(sock)
                except (LabelError, OSError) as e:
                    problems = [f'it stopped answering ({e})']
                    break
                done = count - before
                if done >= copies or problems:
                    break
    if done >= copies:
        return f'Printed {copies} label{"s" if copies > 1 else ""}: {" / ".join(lines)}'
    why = ' and '.join(problems) or 'it gives no reason'
    raise LabelError(f'The label was sent, but the printer reports {max(done, 0)} of {copies} printed: {why}. '
                     'The rest can still come out once that is fixed, so check before printing it again.')


# ---------- MCP ----------

TOOLS = [
    {
        'name': 'print_label',
        'title': 'Print label',
        'description': 'Print a name on a 2 x 1 inch label on the Zebra label printer, in large centered bold '
                       'letters. Line breaks and letter size are chosen automatically. Prints right away and '
                       'returns once the labels are out, or says what is wrong with the printer. '
                       'Call it once for each different label.',
        'inputSchema': {
            'type': 'object',
            'properties': {
                'text': {'type': 'string', 'description': 'The words on the label, for example "Hose clamps".'},
                'copies': {'type': 'integer', 'minimum': 1, 'maximum': MAX_COPIES, 'default': 1},
            },
            'required': ['text'],
            'additionalProperties': False,
        },
        'annotations': {'readOnlyHint': False, 'destructiveHint': False, 'idempotentHint': False,
                        'openWorldHint': False},
    },
    {
        'name': 'printer_status',
        'title': 'Label printer status',
        'description': 'Say whether the label printer is ready, or what is wrong with it. Prints nothing.',
        'inputSchema': {'type': 'object', 'properties': {}, 'additionalProperties': False},
        'annotations': {'readOnlyHint': True, 'openWorldHint': False},
    },
]
CALLS = {'print_label': print_label, 'printer_status': printer_status}


def call_tool(params):
    name, args = params.get('name'), params.get('arguments') or {}
    schema = next((t['inputSchema'] for t in TOOLS if t['name'] == name), None)
    if schema is None:
        return None
    try:
        unknown = set(args) - set(schema['properties'])
        missing = set(schema.get('required', ())) - set(args)
        if unknown or missing:
            raise LabelError(f'Wrong arguments: {", ".join(sorted(unknown | missing))}.')
        text, failed = CALLS[name](**args), False
    except LabelError as e:
        text, failed = str(e), True
    except OSError as e:
        text, failed = f'Lost the connection to the printer ({e}). Check whether the label came out.', True
    return {'content': [{'type': 'text', 'text': text}], 'isError': failed}


def answer(message):
    """Return the JSON-RPC reply to one message, or None for a notification."""
    if not isinstance(message, dict) or not isinstance(message.get('method'), str):
        return {'jsonrpc': '2.0', 'id': None, 'error': {'code': -32600, 'message': 'Invalid request'}}
    if 'id' not in message:
        return None
    method, params = message['method'], message.get('params')
    params = params if isinstance(params, dict) else {}
    reply = {'jsonrpc': '2.0', 'id': message['id']}
    if method == 'initialize':
        asked = params.get('protocolVersion')
        reply['result'] = {
            'protocolVersion': asked if asked in VERSIONS else VERSIONS[0],
            'capabilities': {'tools': {}},
            'serverInfo': {'name': 'label-printer', 'version': '1.0.0'},
        }
    elif method == 'ping':
        reply['result'] = {}
    elif method == 'tools/list':
        reply['result'] = {'tools': TOOLS}
    elif method == 'tools/call' and isinstance(params.get('arguments') or {}, dict):
        reply['result'] = call_tool(params)
        if reply['result'] is None:
            del reply['result']
            reply['error'] = {'code': -32602, 'message': f'Unknown tool: {params.get("name")}'}
    else:
        reply['error'] = {'code': -32601, 'message': f'Method not found: {method}'}
    return reply


class ToolHandler(BaseHTTPRequestHandler):
    timeout = 20

    def do_POST(self):
        # Browsers send Origin, and tunnels and proxies on the internet side send Cf-Ray.
        # No client of this server does either, so a web page can't reach the printer through it.
        if self.headers.get('Origin') or self.headers.get('Cf-Ray'):
            return self.reply(403)
        if self.path.split('?')[0] != '/mcp':
            return self.reply(404)
        try:
            length = int(self.headers.get('Content-Length', 0))
            if not 0 < length <= 65536:
                return self.reply(413)
            message = json.loads(self.rfile.read(length))
        except ValueError:
            return self.reply(400)
        result = answer(message)
        self.reply(202 if result is None else 200, result)

    def do_GET(self):
        self.reply(405)      # no server-to-client stream

    do_DELETE = do_GET       # no sessions to end

    def reply(self, code, obj=None):
        body = b'' if obj is None else json.dumps(obj).encode()
        self.send_response(code)
        if body:
            self.send_header('Content-Type', 'application/json')
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format, *args):
        log.info(format % args)


def start():
    server = ThreadingHTTPServer(('0.0.0.0', MCP_PORT), ToolHandler)
    server.daemon_threads = True
    threading.Thread(target=server.serve_forever, daemon=True).start()
    log.info(f'Print label tool on http://0.0.0.0:{MCP_PORT}/mcp')
    return server
