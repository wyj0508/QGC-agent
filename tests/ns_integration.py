"""Full API/AI -> Runtime -> ControlService -> real helper -> simulated aircraft.

The airframe is deliberately a fake, not PX4 SITL. Uses real UDP, NFQUEUE, raw
injection, HTTP, IPC and (when SDK path supplied) the official MCP stdio client.
"""
import asyncio
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from pymavlink.dialects.v20 import common as m
from qgc_agent.config import AppConfig, ApiConfig, LinkConfig
from qgc_agent.mavlink_codec import decode_frames_safe
from qgc_agent.runtime import Runtime
from qgc_agent.telemetry import VehicleKey
from ns_e2e import build, wait_for

QGC = ('127.0.0.1', 14550)
PX4 = ('127.0.0.2', 18570)
KEY = VehicleKey('integration', 7, 1)


class Airframe:
    def __init__(self):
        self.mode = 3 << 16
        self.commanded = []
        self.stop_event = threading.Event()
        self.qgc = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.px4 = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.qgc.bind(QGC)
        self.px4.bind(PX4)
        self.qgc.setblocking(False)
        self.px4.settimeout(.02)
        self.thread = threading.Thread(target=self.loop, daemon=True)
        self.thread.start()

    def send(self, msg):
        self.px4.sendto(build(msg, sysid=7, compid=1), QGC)

    def loop(self):
        last = 0
        while not self.stop_event.is_set():
            if time.monotonic()-last > .05:
                last = time.monotonic()
                self.send(m.MAVLink_heartbeat_message(2, 12, 129, self.mode, 4, 3))
                self.send(m.MAVLink_local_position_ned_message(1, 0, 0, -2, 0, 0, 0))
                self.send(m.MAVLink_extended_sys_state_message(0, 2))
                self.qgc.sendto(build(m.MAVLink_heartbeat_message(6, 8, 0, 0, 4, 3)), PX4)
                try:
                    while self.qgc.recvfrom(65535):
                        pass
                except BlockingIOError:
                    pass
            try:
                raw, addr = self.px4.recvfrom(65535)
            except socket.timeout:
                continue
            for frame, msg in decode_frames_safe(raw)[0]:
                if msg is None or frame.sysid != 254:
                    continue
                self.commanded.append((time.monotonic(), frame, msg, addr))
                assert addr == QGC
                assert msg.target_system == 7 and msg.target_component == 1
                if msg.get_type() == 'COMMAND_LONG':
                    if msg.command == 176:
                        assert (msg.param2, msg.param3) in ((6, 0), (4, 3))
                        self.mode = int(msg.param2) << 16 | int(msg.param3) << 24
                    self.send(m.MAVLink_command_ack_message(msg.command, 0,
                        target_system=frame.sysid, target_component=frame.compid))

    def close(self):
        self.stop_event.set()
        self.thread.join(1)
        self.qgc.close()
        self.px4.close()


class Model(BaseHTTPRequestHandler):
    response = None
    def do_POST(self):
        request = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
        assert request['messages'] and self.headers['Authorization'] == 'Bearer test-only'
        payload = json.dumps({'choices': [{'message': {'content': json.dumps(self.response)}}]}).encode()
        self.send_response(200)
        self.send_header('Content-Length', str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)
    def log_message(self, *args):
        pass


def official_mcp(socket_path):
    # Separate process so SDK dependencies don't affect the application environment.
    script = '''import asyncio,json,sys
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
async def run():
 params=StdioServerParameters(command=sys.executable,args=['-B','-m','qgc_agent','mcp','--socket',sys.argv[1]])
 async with stdio_client(params) as (r,w):
  async with ClientSession(r,w) as s:
   await s.initialize()
   tools=await s.list_tools()
   assert len(tools.tools)==13
   def is_err(r): return bool(getattr(r,'is_error',getattr(r,'isError',False)))
   result=await s.call_tool('vehicle.list',{})
   assert not is_err(result) and json.loads(result.content[0].text)[0]['key']['sysid']==7
   result=await s.call_tool('control.submit',dict(vehicle=dict(link_id='integration',sysid=7,compid=1),kind='velocity',frame='LOCAL_NED',vector=[.2,0,0],duration_s=.2))
   assert not is_err(result), result
   action=json.loads(result.content[0].text)['action_id']
   for _ in range(150):
    status=await s.call_tool('control.status',dict(action_id=action))
    state=json.loads(status.content[0].text)
    if state['terminal']:
     assert state['state']=='completed',state
     break
    await asyncio.sleep(.05)
   else: raise AssertionError('MCP action timeout')
   result=await s.call_tool('geometry.plan',dict(instruction='画边长 5m 的方'))
   assert not is_err(result),result
   assert len(json.loads(result.content[0].text)['intent']['path'])==16
   result=await s.call_tool('geometry.start',dict(instruction='画边长 5m 的方',vehicle=dict(link_id='integration',sysid=7,compid=1)))
   assert not is_err(result),result
   for _ in range(100):
    status=await s.call_tool('control.status',{})
    if json.loads(status.content[0].text)['active'] is not None: break
    await asyncio.sleep(.05)
   else: raise AssertionError('geometry skill action missing')
   stopped=await s.call_tool('skill.stop',dict(skill_id='geometry'))
   assert not is_err(stopped),stopped
asyncio.run(run())
'''
    env = dict(os.environ, PYTHONPATH='/tmp/qgc-agent-validation-sdk:'+str(Path.cwd()))
    subprocess.run([sys.executable, '-B', '-c', script, socket_path], check=True, env=env, timeout=15)


def main():
    if os.geteuid() != 0 or Path('/proc/self/uid_map').read_text().split() == ['0', '0', '4294967295']:
        raise RuntimeError('only run in unshare -Urn')
    with tempfile.TemporaryDirectory() as tmp:
        airframe = Airframe()
        server = HTTPServer(('127.0.0.1', 0), Model)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        os.environ['QGC_AGENT_INTEGRATION_KEY'] = 'test-only'
        config = AppConfig(link=LinkConfig(link_id=KEY.link_id, px4_addresses=[PX4[0]]),
                           skills_root=tmp+'/skills',
                           api=ApiConfig(enabled=True, base_url=f'http://127.0.0.1:{server.server_port}',
                                         secret_ref='env:QGC_AGENT_INTEGRATION_KEY'))
        runtime = Runtime(config, socket_path=tmp+'/ipc/runtime.sock')
        try:
            runtime.start()
            wait_for(lambda: runtime.telemetry.snapshot(KEY) is not None)
            time.sleep(.15)
            Model.response = dict(schema_version=1, vehicle=KEY.to_dict(), steps=[
                dict(kind='velocity', frame='LOCAL_NED', vector=[.5,0,0], duration_s=.2),
                dict(kind='acceleration', frame='BODY_NED', vector=[.2,0,0], duration_s=.2)])
            result = runtime.agent.ask('向北飞再向前加速', KEY)
            assert result['state'] == 'completed', result
            assert any(e[2].get_type() == 'SET_POSITION_TARGET_LOCAL_NED' and e[2].type_mask == 0xC3F for e in airframe.commanded)
            print('PASS real HTTP model -> strict plan -> both motion kinds -> leased helper -> target 7 -> ACK/HOLD completion')
            before = len(airframe.commanded)
            Model.response = dict(schema_version=1, vehicle=KEY.to_dict(), steps=[
                dict(kind='velocity', vector=[100,0,0], duration_s=1)])
            assert runtime.agent.ask('invalid', KEY)['state'] == 'failed'
            assert len(airframe.commanded) == before
            print('PASS invalid model plan produces zero packets across the complete stack')
            runtime.skills.deploy(str(Path('examples/skills/timed_motion').resolve()))
            runtime.skills.start('timed_motion', KEY)
            wait_for(lambda: runtime.control.active_action_id() is not None)
            runtime.skills.stop('timed_motion')
            wait_for(lambda: runtime.control.active_action_id() is None)
            assert not runtime.skills.status('timed_motion')['running']
            print('PASS deployed subprocess Skill uses real control and stopping it cancels its active action')
            if Path('/tmp/qgc-agent-validation-sdk/mcp').exists():
                official_mcp(runtime.socket_path)
                print('PASS official MCP SDK stdio initialize/list/valid action/status/geometry plan/start over real IPC and real helper')
            else:
                raise AssertionError('official MCP SDK missing')
        finally:
            runtime.stop()
            airframe.close()
            server.shutdown()
        print('Full-stack namespace integration passed (fake airframe, not SITL)')


if __name__ == '__main__':
    main()
