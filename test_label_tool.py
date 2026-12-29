"""python3 -m unittest test_label_tool    (uses a fake printer, prints nothing)"""
import json
import re
import socket
import threading
import unittest
import urllib.error
import urllib.request

import label_tool as t


class FakePrinter:
    def __init__(self, **state):
        self.s = dict(paper=0, pause=0, lid=0, count=100, prints=True, jams_after=None, jobs=[])
        self.s.update(state)
        self.sock = socket.create_server(('127.0.0.1', 0))
        threading.Thread(target=self.run, daemon=True).start()

    def run(self):
        while True:
            try:
                c, _ = self.sock.accept()
            except OSError:
                return
            with c:
                while data := c.recv(4096):
                    s = self.s
                    if data == b'~HS':
                        c.sendall(f'\x02030,{s["paper"]},{s["pause"]},0210,000,0,0,0,000,0,0,0\x03\r\n'
                                  f'\x02000,0,{s["lid"]},0,0,2,3,0,00000000,1,000\x03\r\n\x020000,0\x03\r\n'.encode())
                    elif b'odometer' in data:
                        c.sendall(b'"%d"' % s['count'])
                    else:
                        s['jobs'].append(data.decode())
                        n = int(data.decode().split('^PQ')[1].split('^')[0])
                        if s['jams_after'] is not None:
                            s['count'] += s['jams_after']
                            s['paper'] = 1
                        elif s['prints']:
                            s['count'] += n


class LabelTool(unittest.TestCase):
    def printer(self, **state):
        p = FakePrinter(**state)
        self.addCleanup(p.sock.close)
        t.PRINTER = p.sock.getsockname()
        return p.s

    def call(self, **args):
        r = t.answer({'jsonrpc': '2.0', 'id': 1, 'method': 'tools/call',
                      'params': {'name': 'print_label', 'arguments': args}})['result']
        return r['isError'], r['content'][0]['text']

    def test_plain_name(self):
        self.assertEqual(t.make_zpl('JST connectors')[0],
                         '^XA^CI28^PW408^LL203^LH0,0^FO141,18^A0N,86,86^FDJST^FS'
                         '^FO17,108^A0N,86,86^FDconnectors^FS^PQ1^XZ')

    def test_every_label_stays_inside_the_edges(self):
        for text in ('O-rings', 'Relays', 'Hose clamps', 'Keystone pass-throughs, misc', 'WWWWW MMMMM', '10 1/2 in lag bolts'):
            for style in ('auto', 'shelf'):
                zpl = t.make_zpl(text, style=style)[0]
                self.assertNotIn('^FB', zpl)     # a line too wide for ^FB prints its end on top of itself
                for x, y, size, words in re.findall(r'\^FO(\d+),(\d+)\^A0N,(\d+),\d+(?:\^FR)?\^FD(.*?)\^FS', zpl):
                    self.assertLessEqual(int(x) + t.text_width(words) * int(size), 400, words)
                    self.assertLessEqual(int(y) + int(size), 203, words)

    def test_hardware_gets_a_size_block(self):
        for text, lines in {'3 in black deck screws': ['3 inch', 'Black', 'deck', 'screws'],
                            '1 1/4 in gray deck screws': ['1 1/4 inch', 'Gray deck', 'screws'],
                            '1-1/4" gray deck screws': ['1 1/4 inch', 'Gray deck', 'screws'],
                            '1.5 inch common nails': ['1.5 inch', 'Common', 'nails'],
                            '5/16 in toggle bolts': ['5/16 inch', 'Toggle', 'bolts'],
                            '10 mm washers': ['10 mm', 'Washers']}.items():
            zpl, got = t.make_zpl(text)
            self.assertEqual(got, lines)
            self.assertIn('^GB152,203,152^FS', zpl)

    def test_other_names_stay_plain(self):
        for text in ('Hose clamps', '4 in duct parts', '220V cable, dryer cords', 'Cat 6 keystone jacks',
                     '3 in one oil', 'Deck screws', 'in screws'):
            self.assertNotIn('^GB', t.make_zpl(text)[0], text)
        self.assertNotIn('^GB', t.make_zpl('3 in zinc screws', style='plain')[0])
        self.assertIn('^GB152', t.make_zpl('4 in duct parts', style='size')[0])

    def test_shelf_is_white_on_black(self):
        zpl = t.make_zpl('Plumbing and garden', style='shelf')[0]
        self.assertIn('^FO0,0^GB408,203,203^FS', zpl)
        self.assertEqual(zpl.count('^FR'), 2)

    def test_prints_copies(self):
        s = self.printer()
        self.assertEqual(self.call(text='Hose  clamps', copies=2), (False, 'Printed 2 labels: Hose / clamps'))
        self.assertEqual(len(s['jobs']), 1)
        self.assertIn('^PQ2^XZ', s['jobs'][0])

    def test_problem_means_nothing_is_sent(self):
        for state, words in (({'paper': 1}, 'out of labels'), ({'lid': 1}, 'lid is open')):
            s = self.printer(**state)
            failed, text = self.call(text='Fuses')
            self.assertTrue(failed)
            self.assertIn(words, text)
            self.assertEqual(s['jobs'], [])

    def test_paused_printer_is_resumed(self):
        s = self.printer(pause=1)
        self.assertFalse(self.call(text='Fuses')[0])
        self.assertTrue(s['jobs'][0].startswith('~PS^XA'))

    def test_runs_out_halfway(self):
        self.printer(jams_after=1)
        failed, text = self.call(text='Fuses', copies=3)
        self.assertTrue(failed)
        self.assertIn('1 of 3 printed: it is out of labels', text)

    def test_bad_input(self):
        s = self.printer()
        for args in ({'text': ' '}, {'text': '^XA'}, {'text': 'a', 'copies': 0}, {'text': 'a', 'copies': 21},
                     {'text': 'a', 'copies': True}, {'text': 'word ' * 24}, {'text': 'a ' * 5000}, {'text': 5}, {},
                     {'text': 'a', 'x': 1}, {'text': 'a', 'style': 'neon'},
                     {'text': 'Hose clamps', 'style': 'size'}):
            self.assertTrue(self.call(**args)[0], args)
        self.assertEqual(s['jobs'], [])

    def test_http(self):
        t.MCP_PORT = 0
        server = t.start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        url = f'http://127.0.0.1:{server.server_address[1]}/mcp'

        def post(body, **headers):
            try:
                with urllib.request.urlopen(urllib.request.Request(url, json.dumps(body).encode(), headers)) as r:
                    return r.status, r.read()
            except urllib.error.HTTPError as e:
                e.close()
                return e.code, b''
        ping = {'jsonrpc': '2.0', 'id': 1, 'method': 'ping'}
        self.assertEqual(post(ping)[0], 200)
        self.assertEqual(post({'jsonrpc': '2.0', 'method': 'notifications/initialized'}), (202, b''))
        self.assertEqual(post(ping, Origin='https://example.com')[0], 403)
        self.assertEqual(post(ping, **{'Cf-Ray': 'x'})[0], 403)


if __name__ == '__main__':
    unittest.main()
