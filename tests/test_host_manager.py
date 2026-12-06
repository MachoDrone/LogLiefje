"""Offline regressions for repeated host/container Host Manager evidence."""
import contextlib
import io
import json
import os
from pathlib import Path
import shutil
import socket
import subprocess
import tempfile
import threading
import time
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from test_probes import probe_module


MANAGER = 'host-manager.k8s.prd.nos.ci'

# Execute the shipped JavaScript, replacing transports before its imports run.
# Every unexpected network path fails closed; bodies and headers are tripwires.
PRELOAD = r"""
const assert=require('assert'), dns=require('dns'), fs=require('fs');
const events=require('diagnostics_channel');
const mode=process.env.HM_FIXTURE;
const target='host-manager.k8s.prd.nos.ci';
const secret='FIXTURE-SECRET-MUST-NOT-APPEAR';
const unsafe=()=>{throw new Error('unexpected real transport');};
require('net').connect=unsafe;
require('net').createConnection=unsafe;
require('tls').connect=unsafe;
require('http').get=unsafe;
require('https').get=unsafe;
require('http').request=unsafe;
require('https').request=unsafe;
require('dgram').createSocket=unsafe;
const read=fs.readFileSync;
fs.readFileSync=function(path,...args){
  if(path==='/etc/resolv.conf') return 'nameserver 192.0.2.53\n';
  return read.call(this,path,...args);
};
dns.promises.lookup=async host=>{
  assert.strictEqual(host,target);
  if(mode==='dns-failure') throw Object.assign(new Error(secret),
    {code:'EAI_AGAIN',syscall:'getaddrinfo',hostname:target});
  if(mode==='timeout') return new Promise(()=>{});
  return [{address:'192.0.2.40',family:4},{address:'2001:db8::40',family:6}];
};
dns.lookup=unsafe;
const nativeSetTimeout=global.setTimeout;
if(mode==='timeout') global.setTimeout=(callback,delay,...args)=>{
  assert(Number.isFinite(delay)&&delay>0&&delay<=15000,'unbounded timer');
  return nativeSetTimeout(callback,delay,...args);
};
global.fetch=async (url,options={})=>{
  assert.strictEqual(String(url),'https://'+target+'/');
  assert.strictEqual(options.method||'GET','GET');
  assert(!options.headers || Object.keys(options.headers).length===0,'request headers');
  assert(!options.body,'request body');
  assert(!options.credentials || options.credentials==='omit','cookies');
  assert(['manual','error'].includes(options.redirect),'automatic redirect');
  if(mode==='nested-error') {
    const cause=new AggregateError([
      Object.assign(new Error('token='+secret),
        {code:'EAI_AGAIN',syscall:'getaddrinfo',hostname:target,address:'192.0.2.40',port:443}),
      Object.assign(new Error('Authorization: Bearer '+secret),
        {code:'ETIMEDOUT',address:'2001:db8::40',port:443})
    ],secret);
    cause.code='UND_ERR_CONNECT_TIMEOUT';
    throw Object.assign(new Error('fetch failed '+secret),{cause});
  }
  if(mode==='timeout') return new Promise((_,reject)=>{
    assert(options.signal,'missing abort signal');
    options.signal.addEventListener('abort',()=>reject(Object.assign(new Error(secret),
      {name:'AbortError',code:'ABORT_ERR'})),{once:true});
  });
  events.channel('undici:client:connected').publish({
    connectParams:{hostname:target,port:443},
    socket:{remoteAddress:'192.0.2.40',remotePort:443}
  });
  return {status:mode==='http-503'?503:404,
    body:{cancel:async()=>{}},
    get headers(){throw new Error('response headers must not be read');},
    text:unsafe,json:unsafe,arrayBuffer:unsafe};
};
"""


class HostManagerTests(unittest.TestCase):
    def setUp(self):
        self.mod = probe_module()
        self.node = self.mod['Node']('b'*64, 'nosana-node', 'nosana/nosana-node:1.1.101', 'running')

    def sample(self, *, code=None, status=404):
        return {'started':'2026-12-06T15:08:00.000Z', 'node':'v24.22.2', 'undici':'7.22.0',
                'dns':{'addresses':[] if code else ['192.0.2.40'],
                       'error':[code] if code else [], 'ms':1},
                'https':{'status':status, 'remote':[], 'attempted':[],
                         'error':[], 'ms':2}}

    def run_payload(self, mode):
        node = shutil.which('node')
        if not node:
            self.skipTest('Node.js required to exercise the shipped Host Manager payload')
        with tempfile.TemporaryDirectory() as directory:
            preload = Path(directory)/'fixture.cjs'
            preload.write_text(PRELOAD)
            proc = subprocess.run([node, '--require', str(preload), '-e',
                                   self.mod['HOST_MANAGER_CHECKS']],
                                  env=dict(os.environ, HM_FIXTURE=mode),
                                  capture_output=True, text=True, timeout=16)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertNotIn('FIXTURE-SECRET', proc.stdout)
        return json.loads(proc.stdout)

    def test_actual_node_probe_preserves_404_and_runtime_versions(self):
        result = self.run_payload('healthy')
        self.assertEqual(result['https']['status'], 404)
        self.assertEqual(result['https']['error'], [])
        self.assertEqual(set(result['dns']['addresses']), {'192.0.2.40','2001:db8::40'})
        self.assertRegex(result['node'], r'^v\d+\.\d+\.\d+')
        self.assertRegex(result['undici'], r'^\d+\.\d+\.\d+')
        self.assertRegex(result['started'], r'^\d{4}-\d{2}-\d{2}T.*Z$')

    def test_actual_node_probe_separates_http_error_from_transport_and_dns_errors(self):
        http = self.run_payload('http-503')
        self.assertEqual(http['https']['status'], 503)
        self.assertEqual(http['https']['error'], [])
        dns = self.run_payload('dns-failure')
        self.assertIn('EAI_AGAIN', str(dns['dns']['error']))
        self.assertEqual(dns['dns']['addresses'], [])
        self.assertEqual(dns['https']['status'], 404)
        transport = self.run_payload('nested-error')
        self.assertIsNone(transport['https']['status'])
        for code in ('UND_ERR_CONNECT_TIMEOUT', 'EAI_AGAIN', 'ETIMEDOUT'):
            self.assertIn(code, str(transport['https']['error']))
        self.assertEqual(set(transport['https']['attempted']), {'192.0.2.40','2001:db8::40'})

    def test_actual_node_probe_times_out_without_losing_the_round(self):
        result = self.run_payload('timeout')
        self.assertIsNone(result['https']['status'])
        self.assertTrue(result['https']['error'])
        self.assertTrue(result['dns']['error'])

    def test_rounds_preserve_dns_failure_then_success_and_separate_http_503(self):
        outcomes = iter([self.sample(code='EAI_AGAIN'), self.sample(), self.sample(status=503)])
        output = io.StringIO()
        with patch.dict(self.mod, host_manager_host_sample=lambda: next(outcomes)):
            with contextlib.redirect_stdout(output):
                self.mod['host_manager_report']([], samples=3, interval=1)
        report = output.getvalue()
        self.assertIn('EAI_AGAIN', report)
        self.assertIn('192.0.2.40', report)
        self.assertIn('HTTP 404', report)
        self.assertIn('HTTP=503', report)
        self.assertIn(MANAGER, report)
        self.assertIn('v24.22.2', report)
        self.assertIn('7.22.0', report)

    def test_host_and_all_nodes_start_together_and_rounds_never_overlap(self):
        barrier = threading.Barrier(4, timeout=1)
        lock = threading.Lock()
        calls = {name:0 for name in ('host','node0','node1','node2')}
        starts, ends = {}, {}
        def collect(name):
            with lock:
                round_number = calls[name]
                calls[name] += 1
                starts[(round_number,name)] = time.monotonic()
            barrier.wait()
            # Exceed the requested one-second cadence: a scheduler that starts
            # rounds on a fixed ticker would overlap these samples.
            time.sleep(1.05)
            result = self.sample()
            with lock:
                ends[(round_number,name)] = time.monotonic()
            return result
        targets = [('node%d'%i, ['podman'], self.node._replace(id=str(i)*64,name='node%d'%i))
                   for i in range(3)]
        with patch.dict(self.mod,
                        host_manager_host_sample=lambda:collect('host'),
                        host_manager_node_sample=lambda podman,node:collect(node.name)):
            with contextlib.redirect_stdout(io.StringIO()):
                self.mod['host_manager_report'](targets, samples=2, interval=1)
        self.assertEqual(calls, {name:2 for name in calls})
        for round_number in (0,1):
            launched = [value for (round_id,_),value in starts.items() if round_id==round_number]
            self.assertLess(max(launched)-min(launched), .25)
        self.assertGreaterEqual(min(value for (r,_),value in starts.items() if r==1),
                                max(value for (r,_),value in ends.items() if r==0))

    def test_host_dns_payload_retains_eai_again_and_later_addresses(self):
        answers = [(socket.AF_INET,socket.SOCK_STREAM,6,'',('192.0.2.40',443)),
                   (socket.AF_INET6,socket.SOCK_STREAM,6,'',('2001:db8::40',443,0,0))]
        observed = []
        for reply in (socket.gaierror(socket.EAI_AGAIN,'private resolver details'), answers):
            output = io.StringIO()
            with patch('socket.getaddrinfo', side_effect=reply if isinstance(reply,Exception) else None,
                       return_value=reply) as lookup:
                with contextlib.redirect_stdout(output):
                    exec(self.mod['HOST_MANAGER_DNS'], {})
            lookup.assert_called_once_with(MANAGER,443,type=socket.SOCK_STREAM)
            observed.append(json.loads(output.getvalue()))
            self.assertNotIn('private resolver details', output.getvalue())
        self.assertEqual(observed[0]['error'], ['EAI_AGAIN'])
        self.assertEqual(observed[0]['addresses'], [])
        self.assertEqual(set(observed[1]['addresses']), {'192.0.2.40','2001:db8::40'})
        self.assertEqual(observed[1]['error'], [])

    def test_host_dns_and_https_are_paired_bounded_and_read_only(self):
        barrier = threading.Barrier(2, timeout=1)
        def capture(args, **kwargs):
            self.assertGreater(kwargs['seconds'], 0)
            self.assertLessEqual(kwargs['seconds'], 14)
            barrier.wait()
            if args[0]=='python3':
                self.assertEqual(args[1:], ['-c',self.mod['HOST_MANAGER_DNS']])
                return 0,json.dumps({'addresses':[],'error':['EAI_AGAIN'],'ms':1})
            self.assertEqual(args[0:2], ['curl','--disable'])
            self.assertEqual(args[-1], 'https://'+MANAGER+'/')
            self.assertEqual(args[args.index('--proto')+1], '=https')
            self.assertEqual(args[args.index('--noproxy')+1], '*')
            self.assertEqual(args[args.index('--output')+1], '/dev/null')
            self.assertLessEqual(float(args[args.index('--max-time')+1]), 12)
            for forbidden in ('--insecure','-k','--location','-L','--user','-u',
                              '--header','-H','--data','--data-binary','--upload-file',
                              '--request','-X','--cookie','--netrc'):
                self.assertNotIn(forbidden,args)
            return 0,'404\t192.0.2.40\t0.002'
        with patch.dict(self.mod,capture=capture):
            value = self.mod['host_manager_host_sample']()
        self.assertEqual(value['dns']['error'], ['EAI_AGAIN'])
        self.assertEqual(value['https']['status'], 404)
        self.assertEqual(value['https']['remote'], ['192.0.2.40'])
        self.assertEqual(value['https']['error'], [])

    def test_dead_container_exec_and_host_subprocess_timeout_are_explicit(self):
        # A container can vanish after discovery. No retry hides that failure.
        calls = []
        def capture(args, **kwargs):
            calls.append((args,kwargs))
            return (127 if args[:1]==['podman'] else 124), 'PRIVATE OUTPUT'
        with patch.dict(self.mod,capture=capture):
            dead = self.mod['host_manager_node_sample'](['podman'],self.node)
            host = self.mod['host_manager_host_sample']()
        self.assertEqual(dead['https']['error'], ['PROBE_UNAVAILABLE'])
        self.assertEqual(host['dns']['error'], ['DNS_TIMEOUT'])
        self.assertEqual(host['https']['error'], ['PROBE_TIMEOUT'])
        self.assertNotIn('PRIVATE',json.dumps([dead,host]))
        self.assertEqual(len(calls),3)
        container_args, bounds = calls[0]
        self.assertIn('NODE_OPTIONS=',container_args)
        self.assertIn('NODE_TLS_REJECT_UNAUTHORIZED=1',container_args)
        self.assertIn('NODE_USE_ENV_PROXY=0',container_args)
        self.assertLessEqual(bounds['seconds'],14)

    def test_stopped_nodes_duplicate_targets_and_sample_limits_are_explicit(self):
        node_calls, host_calls = [], []
        targets = [('live',['podman'],self.node),('duplicate',['podman'],self.node),
                   ('stopped',['podman'],self.node._replace(id='c'*64,state='Exited (0)'))]
        fake_time = SimpleNamespace(monotonic=time.monotonic,sleep=lambda seconds:None)
        for requested, expected in ((1,1),(30,30),(0,6),(31,6),('invalid',6)):
            host_calls.clear()
            node_calls.clear()
            output=io.StringIO()
            with patch.dict(self.mod,time=fake_time,
                            host_manager_host_sample=lambda:host_calls.append(1) or self.sample(),
                            host_manager_node_sample=lambda podman,node:node_calls.append(node.id) or self.sample()):
                with contextlib.redirect_stdout(output):
                    self.mod['host_manager_report'](targets,samples=requested,interval=1)
            self.assertEqual(len(host_calls),expected)
            self.assertEqual(node_calls,[self.node.id]*expected)
            self.assertIn('stopped: skipped (container Exited (0))',output.getvalue())

    def test_rendering_ignores_untrusted_payload_fields(self):
        value=self.sample()
        value.update(started='SECRET',node='SECRET',undici='SECRET',headers='SECRET')
        value['https'].update(remote=['SECRET','192.0.2.40'],attempted=['SECRET'],
                              status='SECRET',error=['SECRET=value','EAI_AGAIN'],body='SECRET')
        report='\n'.join(self.mod['manager_sample_lines'](value))
        self.assertNotIn('SECRET',report)
        self.assertIn('EAI_AGAIN',report)
        self.assertIn('192.0.2.40',report)

    def test_body_limit_keeps_received_status_and_empty_output_is_not_success(self):
        def capture(args, **kwargs):
            if args[0] == 'python3':
                return 0, '{}'
            return 63, '404\t192.0.2.40\t0.002'
        with patch.dict(self.mod, capture=capture):
            value = self.mod['host_manager_host_sample']()
        report = '\n'.join(self.mod['manager_sample_lines'](value))
        self.assertIn('CURL_BODY_LIMIT', report)
        self.assertIn('HTTP=404', report)
        self.assertIn('HTTPS reached; endpoint health untested', report)
        self.assertIn('DNS_NO_ADDRESSES', report)
        malformed = '\n'.join(self.mod['manager_sample_lines']({}))
        self.assertEqual(malformed.count('INVALID_PROBE_OUTPUT'), 2)
        self.assertNotIn('error=none', malformed)

    def test_manager_wrapper_cap_preserves_existing_frpc_inventory(self):
        wrappers = [self.node._replace(id='%064x'%i, name='podman-%d'%i,
                    image='nosana/podman:v1.1.2') for i in range(9)]
        inventories, sampled = [], []
        def inventory(command):
            if command == ['docker']:
                return wrappers
            inventories.append(command)
            return [self.node]
        output = io.StringIO()
        with patch.dict(self.mod, inventory=inventory, node_checks=lambda *args: [],
                        host_manager_report=lambda targets: sampled.extend(targets)):
            with contextlib.redirect_stdout(output):
                self.mod['report']()
        self.assertEqual(len(sampled), 8)
        self.assertEqual(len(inventories), 9)
        self.assertIn('Wrapper podman-8', output.getvalue())
        self.assertIn('Host Manager sampling inventory limited to 8', output.getvalue())
        self.assertIn('1 additional wrappers skipped for sampling', output.getvalue())

    def test_discovery_samples_nodes_without_frpc_and_reports_missing_containers(self):
        wrapper = self.node._replace(id='1'*64,name='podman-a',image='nosana/podman:v1.1.2')
        empty = wrapper._replace(id='2'*64,name='podman-empty')
        unavailable = wrapper._replace(id='3'*64,name='podman-unavailable')
        stopped = wrapper._replace(id='4'*64,name='podman-stopped',state='Exited (0)')
        dead_node = self.node._replace(id='c'*64,name='stopped-node',state='Exited (0)')
        inventories, hosts, nodes = [], [], []
        def inventory(command):
            inventories.append(command)
            if command==['docker']:
                return [wrapper,empty,unavailable,stopped]
            if command==['docker','exec',wrapper.id,'podman']:
                return [self.node,dead_node]
            if command==['docker','exec',empty.id,'podman']:
                return []
            if command==['docker','exec',unavailable.id,'podman']:
                return None
            self.fail('Unexpected inventory: '+repr(command))
        output=io.StringIO()
        with patch.dict(os.environ,LL_NETWORK_SAMPLES='1',LL_NETWORK_INTERVAL='1'):
            with patch.dict(self.mod,inventory=inventory,node_checks=lambda *args:[],
                            host_manager_host_sample=lambda:hosts.append(1) or self.sample(),
                            host_manager_node_sample=lambda cmd,node:nodes.append((cmd,node.id)) or self.sample()):
                with contextlib.redirect_stdout(output):
                    self.mod['report']()
        self.assertEqual(hosts,[1])
        self.assertEqual(nodes,[(['docker','exec',wrapper.id,'podman'],self.node.id)])
        self.assertEqual(len(inventories),4)
        report=output.getvalue()
        for marker in ('No matching FRPC container found', 'stopped-node',
                       'skipped (container Exited (0))', 'Podman inventory unavailable',
                       'wrapper Exited (0)'):
            self.assertIn(marker,report)

    def test_host_only_diagnostics_run_when_docker_inventory_is_unavailable(self):
        calls=[]
        output=io.StringIO()
        with patch.dict(os.environ,LL_NETWORK_SAMPLES='1',LL_NETWORK_INTERVAL='1'):
            with patch.dict(self.mod,inventory=lambda command:None,
                            host_manager_host_sample=lambda:calls.append(1) or self.sample()):
                with contextlib.redirect_stdout(output):
                    self.mod['report']()
        self.assertEqual(calls,[1])
        self.assertIn('Docker inventory unavailable',output.getvalue())
        self.assertIn('round 1 HOST',output.getvalue())

    def test_node_cap_is_visible_and_does_not_omit_the_host(self):
        calls=[]
        targets=[('node%d'%i,['podman'],self.node._replace(id=('%064x'%i))) for i in range(33)]
        output=io.StringIO()
        with patch.dict(self.mod,
                        host_manager_host_sample=lambda:calls.append('host') or self.sample(),
                        host_manager_node_sample=lambda cmd,node:calls.append(node.id) or self.sample()):
            with contextlib.redirect_stdout(output):
                self.mod['host_manager_report'](targets,samples=1,interval=1)
        self.assertEqual(len(calls),33)
        self.assertEqual(calls.count('host'),1)
        self.assertNotIn('%064x'%32,calls)
        self.assertIn('node32: skipped (32-node probe cap)',output.getvalue())


if __name__ == '__main__':
    unittest.main()
