"""desktop/cdp_gate.js outbound backpressure.

Measured: Neo Desktop's own process grew 227 MB -> 1.5 GB in 7
minutes because the gate wrote Chrome's events to a client that read slower
than Chrome emitted, with no bound. 200 MB of events left a 197 MB write queue.
Now: above the soft mark chatty events are dropped; above the hard mark a
client that cannot keep up is disconnected. Responses are never dropped.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

DESKTOP = Path(__file__).resolve().parents[3] / "desktop"
pytestmark = pytest.mark.skipif(shutil.which("node") is None or not (DESKTOP / "cdp_gate.js").exists(),
                                reason="node or cdp_gate.js missing")

SCRIPT = r"""
// A CDP client that stops reading (slow uplink stand-in) while Chrome keeps emitting events.
const D=process.env.D;const MODE=process.env.MODE;
const {EventEmitter}=require('events');const net=require('net');const crypto=require('crypto');
const {Multiplexer,CdpGate,mintToken}=require(D+'cdp_gate.js');
class FakePipe extends EventEmitter{constructor(){super();this.closed=false;this.sid=0}
 send(o){setImmediate(()=>{if(o.method==='Target.attachToBrowserTarget')this.emit('message',{id:o.id,result:{sessionId:'S1'}});else if(o.id)this.emit('message',{id:o.id,result:{}})})}}
const pipe=new FakePipe();const mux=new Multiplexer(pipe);const tok=mintToken();const gate=new CdpGate({mux,token:tok});
(async()=>{await gate.listen(0);
 const s=net.connect(gate.port,'127.0.0.1');const key=crypto.randomBytes(16).toString('base64');
 s.write(`GET ${gate.browserPath} HTTP/1.1\r\nHost: x\r\nUpgrade: websocket\r\nConnection: Upgrade\r\nSec-WebSocket-Key: ${key}\r\nSec-WebSocket-Version: 13\r\nAuthorization: Bearer ${tok}\r\n\r\n`);
 await new Promise(r=>s.once('data',r)); s.pause(); // client stops reading from here on
 await new Promise(r=>setTimeout(r,200));
 const blob='x'.repeat(256*1024);let sent=0;const rss0=process.memoryUsage().rss;
 for(let i=0;i<800;i++){pipe.emit('message',{sessionId:'S1',method:MODE==='shed'?'Network.dataReceived':'Page.frameNavigated',params:{d:blob}});sent+=blob.length;if(i%50===0)await new Promise(r=>setImmediate(r))}
 await new Promise(r=>setTimeout(r,300));
 const conn=Array.from(gate.conns)[0];
 console.log(JSON.stringify({emitted_mb:sent>>20,gate_conn_alive:!!conn&&!conn.closed,gate_write_queue_mb:conn?(conn.socket.writableLength>>20):'closed',gate_conns:gate.conns.size,rss_growth_mb:((process.memoryUsage().rss-rss0)>>20)}));
 process.exit(0)})();

"""


def _run(mode: str) -> dict:
    env = dict(os.environ, D=str(DESKTOP) + "/", MODE=mode,
               NEO_CDP_OUT_SOFT=str(4 * 1024 * 1024), NEO_CDP_OUT_HARD=str(48 * 1024 * 1024))
    r = subprocess.run(["node", "-e", SCRIPT], capture_output=True, text=True, timeout=60, env=env)
    assert r.returncode == 0, r.stderr
    return json.loads(r.stdout.strip().splitlines()[-1])


def test_chatty_events_are_shed_over_the_soft_mark():
    out = _run("shed")
    assert out["emitted_mb"] == 200
    assert out["gate_conn_alive"] is True            # shedding keeps the client
    assert out["gate_write_queue_mb"] <= 8           # was 197 before the fix


def test_a_client_that_cannot_keep_up_is_disconnected():
    out = _run("hard")                                # un-sheddable events: only the hard mark helps
    assert out["gate_conns"] == 0 or out["gate_conn_alive"] is False
