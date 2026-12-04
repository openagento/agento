import { afterEach, beforeEach, describe, expect, it } from 'vitest';
import { startFixtureServer, tool } from '../fixtures/mcp-test-server/server.js';
import {
  checkAddress, checkUrl, classify, createEgress, createPolicy, guardedLookup, parseAllowList, parseIp,
} from '../../../modules/mcp_gateway/toolbox/egress.js';
import { listUpstreamTools } from '../../../modules/mcp_gateway/toolbox/upstream.js';

// `interfaces: {}` = no own-interface CIDRs (a test box has loopback; production has the compose networks).
const policy = (allowedPrivateHosts = '', interfaces = {}) => createPolicy({ allowedPrivateHosts, interfaces });

describe('parseIp', () => {
  it.each([
    ['1.2.3.4', 4], ['::1', 6], ['::', 6], ['2001:db8::1', 6], ['::ffff:1.2.3.4', 6], ['fe80::1', 6],
  ])('parses %s', (text, family) => expect(parseIp(text)?.family).toBe(family));
  it.each(['', 'a', '1.2.3', '1.2.3.4.5', '256.1.1.1', '010.0.0.1', '::1%eth0', 'fe80::1%lo0', '1:2:3:4:5:6:7:8:9', ':::', null, 5])(
    'refuses %j', (text) => expect(parseIp(text)).toBeNull());
  it('reads the mapped IPv4 tail', () => {
    expect(parseIp('::ffff:127.0.0.1').bytes.slice(12)).toEqual([127, 0, 0, 1]);
    expect(parseIp('::ffff:7f00:1').bytes.slice(12)).toEqual([127, 0, 0, 1]);
  });
});

describe('classify', () => {
  const cls = (text) => classify(parseIp(text));
  it.each([
    ['8.8.8.8', 'public'], ['1.1.1.1', 'public'], ['93.184.216.34', 'public'],
    ['10.1.2.3', 'private'], ['172.16.0.1', 'private'], ['172.31.255.255', 'private'], ['192.168.1.1', 'private'],
    ['100.64.0.1', 'private'], ['127.0.0.1', 'private'], ['169.254.1.1', 'private'],
    ['172.15.0.1', 'public'], ['172.32.0.1', 'public'], ['100.128.0.1', 'public'],
    ['0.0.0.0', 'denied'], ['0.1.2.3', 'denied'], ['224.0.0.1', 'denied'], ['240.0.0.1', 'denied'],
    ['255.255.255.255', 'denied'], ['192.0.2.1', 'denied'], ['198.18.0.1', 'denied'], ['198.51.100.1', 'denied'],
    ['203.0.113.1', 'denied'],
    ['2606:4700::1111', 'public'], ['2001:4860:4860::8888', 'public'],
    ['::1', 'private'], ['fc00::1', 'private'], ['fd12::1', 'private'], ['fe80::1', 'private'],
    ['::', 'denied'], ['ff02::1', 'denied'], ['fec0::1', 'denied'], ['2001:db8::1', 'denied'], ['100::1', 'denied'],
    ['2001::1', 'denied'], ['64:ff9b:1::1', 'denied'], ['3fff::1', 'denied'], ['1::1', 'denied'],
    // forms that carry an IPv4
    ['::ffff:8.8.8.8', 'public'], ['::ffff:127.0.0.1', 'private'], ['::ffff:0.0.0.0', 'denied'],
    ['64:ff9b::808:808', 'public'], ['64:ff9b::7f00:1', 'private'], ['2002:7f00:1::', 'private'], ['2002:808:808::', 'public'],
  ])('%s is %s', (text, expected) => expect(cls(text)).toBe(expected));
});

describe('parseAllowList', () => {
  it('reads CIDRs, IPs, hosts and comments', () => {
    const { cidrs, hosts } = parseAllowList('# on-prem\n10.0.0.0/8\n 192.168.1.5 \nMcp.Corp.Local # box\nfd00::/8\n\n');
    expect(cidrs).toHaveLength(3);
    expect([...hosts]).toEqual(['mcp.corp.local']);
  });
  it.each(['10.0.0.0/33', '10.0.0.0/x', 'bad host', '1.2.3.4/8/9', '::1/129', 'a_b', '-x', '10.0.0.0/'])('refuses the line %j', (line) => {
    expect(() => parseAllowList(line)).toThrow(expect.objectContaining({ code: 'connector_config_invalid' }));
  });
});

describe('checkAddress', () => {
  it('opens a private block only for a listed CIDR or host', () => {
    expect(checkAddress(policy(), '10.0.0.5', 'x.test')).toBe('private');
    expect(checkAddress(policy('10.0.0.0/8'), '10.0.0.5', 'x.test')).toBeNull();
    expect(checkAddress(policy('x.test'), '10.0.0.5', 'x.test')).toBeNull();
    expect(checkAddress(policy('x.test'), '10.0.0.5', 'y.test')).toBe('private');
    expect(checkAddress(policy('10.0.0.0/8'), '11.0.0.5', 'x.test')).toBeNull();   // public anyway
  });
  it('never opens a special-use block, whatever the list says', () => {
    const wide = policy('0.0.0.0/0\n::/0\nx.test');
    for (const ip of ['0.0.0.1', '224.0.0.1', '240.0.0.1', '192.0.2.1', 'ff02::1', 'fec0::1', '2001:db8::1', '::']) {
      expect(checkAddress(wide, ip, 'x.test')).toBe('denied');
    }
  });
  it('refuses the metadata addresses and the own interfaces before the allow-list', () => {
    const own = { eth0: [{ address: '172.18.0.5', cidr: '172.18.0.5/16' }, { address: '::1', cidr: '::1/128' },
      { address: 'fe80::1%eth0', cidr: 'fe80::1/64' }] };
    const p = createPolicy({ allowedPrivateHosts: '0.0.0.0/0\n::/0\n169.254.0.0/16\n172.16.0.0/12\nweb.test', interfaces: own });
    expect(checkAddress(p, '169.254.169.254', 'web.test')).toBe('protected');
    expect(checkAddress(p, 'fd00:ec2::254', 'web.test')).toBe('protected');
    expect(checkAddress(p, '172.18.9.9', 'web.test')).toBe('protected');      // another box of a compose network
    expect(checkAddress(p, '::1', 'web.test')).toBe('protected');
    expect(checkAddress(p, '::ffff:172.18.0.9', 'web.test')).toBe('protected'); // IPv4-mapped form
    expect(checkAddress(p, '64:ff9b::ac12:5', 'web.test')).toBe('protected');   // NAT64 form
    expect(checkAddress(p, '2002:ac12:5::', 'web.test')).toBe('protected');     // 6to4 form
    expect(checkAddress(p, '172.20.0.1', 'web.test')).toBeNull();               // an on-prem box outside them
  });
  it('refuses an unparseable address', () => expect(checkAddress(policy(), 'nope', 'x')).toBe('unparseable'));
});

describe('checkUrl', () => {
  const bad = (url, opts = { hasCredential: false }, p = policy()) =>
    expect(() => checkUrl(p, url, opts));
  it('accepts https to a public host', () => expect(checkUrl(policy(), 'https://example.com/mcp', { hasCredential: true }).host).toBe('example.com'));
  it.each([
    ['ftp://example.com', 'connector_egress_denied'], ['file:///etc/passwd', 'connector_egress_denied'],
    ['http://example.com', 'connector_egress_denied'],
    ['https://user:pw@example.com', 'connector_config_invalid'], ['https://user@example.com', 'connector_config_invalid'],
    ['not a url', 'connector_config_invalid'], ['https://', 'connector_config_invalid'],
    ['https://metadata.google.internal/', 'connector_egress_denied'], ['https://Metadata.Google.Internal./', 'connector_egress_denied'],
    ['https://db/', 'connector_egress_denied'], ['https://mysql:3306/', 'connector_egress_denied'], ['https://toolbox/', 'connector_egress_denied'],
    ['https://runner-1/', 'connector_egress_denied'], ['https://web./', 'connector_egress_denied'], ['https://PROXY/', 'connector_egress_denied'],
    ['https://127.0.0.1/', 'connector_egress_denied'], ['https://[::1]/', 'connector_egress_denied'],
    ['https://2130706433/', 'connector_egress_denied'], ['https://0x7f.1/', 'connector_egress_denied'],
    ['https://0177.0.0.1/', 'connector_egress_denied'], ['https://127.1/', 'connector_egress_denied'],
    ['https://[::ffff:7f00:1]/', 'connector_egress_denied'], ['https://[::ffff:127.0.0.1]/', 'connector_egress_denied'],
    ['https://169.254.169.254/', 'connector_egress_denied'], ['https://[fd00:ec2::254]/', 'connector_egress_denied'],
    ['https://10.0.0.1/', 'connector_egress_denied'], ['https://0.0.0.0/', 'connector_egress_denied'],
    ['https://192.168.0.1:8443/x', 'connector_egress_denied'],
  ])('refuses %s', (url, code) => bad(url).toThrow(expect.objectContaining({ code })));

  it('allows http only for a listed host and only with no credential', () => {
    const p = policy('10.0.0.0/8\nmcp.corp.test');
    expect(checkUrl(p, 'http://10.1.2.3/mcp', { hasCredential: false }).literal).toBe(true);
    expect(checkUrl(p, 'http://mcp.corp.test/mcp', { hasCredential: false }).host).toBe('mcp.corp.test');
    bad('http://10.1.2.3/mcp', { hasCredential: true }, p).toThrow(expect.objectContaining({ code: 'connector_egress_denied' }));
    bad('http://mcp.corp.test/mcp', { hasCredential: true }, p).toThrow(expect.objectContaining({ code: 'connector_egress_denied' }));
    bad('http://other.test/mcp', { hasCredential: false }, p).toThrow(expect.objectContaining({ code: 'connector_egress_denied' }));
    expect(checkUrl(p, 'https://10.1.2.3/mcp', { hasCredential: true }).literal).toBe(true);   // TLS to a listed box
  });
  it('does not let an allow-list open a protected literal', () => {
    const own = { eth0: [{ address: '10.9.0.4', cidr: '10.9.0.4/16' }] };
    const p = createPolicy({ allowedPrivateHosts: '10.0.0.0/8', interfaces: own });
    bad('https://10.9.1.1/', { hasCredential: false }, p).toThrow(expect.objectContaining({ code: 'connector_egress_denied' }));
  });
});

describe('guardedLookup', () => {
  const run = (p, answers, options = { all: true }, host = 'a.test') => new Promise((resolve) => {
    const fake = (_h, _o, cb) => (answers instanceof Error ? cb(answers) : cb(null, answers));
    guardedLookup(p, fake)(host, options, (...args) => resolve(args));
  });
  it('passes when every answer is allowed, in both callback forms', async () => {
    const answers = [{ address: '8.8.8.8', family: 4 }, { address: '2606:4700::1111', family: 6 }];
    expect((await run(policy(), answers))[1]).toEqual(answers);
    expect(await run(policy(), answers, {})).toEqual([null, '8.8.8.8', 4]);
  });
  it('refuses all when ONE answer is not allowed (rebinding to a private address)', async () => {
    const [err] = await run(policy(), [{ address: '8.8.8.8', family: 4 }, { address: '10.0.0.1', family: 4 }]);
    expect(err.name).toBe('EgressDenied');
  });
  it.each([[[]], [[{ address: 'x', family: 4 }]], [[{ family: 4 }]], [[null]], [new Error('ENOTFOUND')]])('refuses %j', async (answers) => {
    const [err] = await run(policy(), answers);
    expect(err).toBeInstanceOf(Error);
  });
});

describe('createEgress against a real server', () => {
  let fixture;
  beforeEach(async () => { fixture = await startFixtureServer({ tools: [tool('a')] }); });
  afterEach(async () => { await fixture.close(); });

  const port = () => new URL(fixture.url).port;
  const open = (extra = {}) => createEgress({ hasCredential: false, allowedPrivateHosts: '', interfaces: {}, ...extra });

  it('refuses loopback by default, with no request at the server', async () => {
    const egress = open();
    await expect(listUpstreamTools(fixture.url, {}, { fetchImpl: egress.fetch })).rejects.toMatchObject({ code: 'connector_egress_denied' });
    expect(fixture.state.requests).toHaveLength(0);
    await egress.close();
  });
  it('refuses a loopback that is the toolbox itself even when listed (own interface)', async () => {
    const own = { lo: [{ address: '127.0.0.1', cidr: '127.0.0.1/8' }] };
    const egress = open({ allowedPrivateHosts: '127.0.0.0/8', interfaces: own });
    await expect(listUpstreamTools(fixture.url, {}, { fetchImpl: egress.fetch })).rejects.toMatchObject({ code: 'connector_egress_denied' });
    expect(fixture.state.requests).toHaveLength(0);
    await egress.close();
  });
  it('reaches a listed host over http when no credential is sent', async () => {
    const egress = open({ allowedPrivateHosts: '127.0.0.1' });
    const found = await listUpstreamTools(fixture.url, {}, { fetchImpl: egress.fetch });
    expect(found.tools.map((t) => t.name)).toEqual(['a']);
    await egress.close();
  });
  it('never sends a credential over http, even to a listed host', async () => {
    const egress = open({ allowedPrivateHosts: '127.0.0.1', hasCredential: true });
    await expect(listUpstreamTools(fixture.url, { 'x-key': 's' }, { fetchImpl: egress.fetch })).rejects.toMatchObject({ code: 'connector_egress_denied' });
    expect(fixture.state.requests).toHaveLength(0);
    await egress.close();
  });
  it('refuses a name that resolves to a private address at connect time (DNS rebinding)', async () => {
    const lookup = (_h, _o, cb) => cb(null, [{ address: '127.0.0.1', family: 4 }]);
    const egress = open({ lookup, allowedPrivateHosts: '' });
    const found = listUpstreamTools(`http://rebind.test:${port()}/mcp`, {}, { fetchImpl: egress.fetch });
    await expect(found).rejects.toMatchObject({ code: 'connector_egress_denied' });   // http, not listed: refused at once
    const egress2 = open({ lookup, allowedPrivateHosts: 'rebind.test\n' });
    // listed by name, so the URL check passes; the address 127.0.0.1 is private and the name is listed: allowed
    const ok = await listUpstreamTools(`http://rebind.test:${port()}/mcp`, {}, { fetchImpl: egress2.fetch });
    expect(ok.tools).toHaveLength(1);
    // the same name, now answering with a protected address, is refused at connect
    const own = { lo: [{ address: '127.0.0.1', cidr: '127.0.0.1/8' }] };
    const egress3 = open({ lookup, allowedPrivateHosts: 'rebind.test', interfaces: own });
    const before = fixture.state.requests.length;
    await expect(listUpstreamTools(`http://rebind.test:${port()}/mcp`, {}, { fetchImpl: egress3.fetch })).rejects.toMatchObject({ code: 'connector_egress_denied' });
    expect(fixture.state.requests).toHaveLength(before);
    await Promise.all([egress, egress2, egress3].map((e) => e.close()));
  });
  it('refuses a 3xx on the optional SSE GET through the guarded fetch', async () => {
    fixture.state.mode = 'get_redirect';
    fixture.state.redirectTo = 'http://127.0.0.1:1/other';
    const egress = open({ allowedPrivateHosts: '127.0.0.1' });
    await expect(listUpstreamTools(fixture.url, {}, { fetchImpl: egress.fetch })).rejects.toMatchObject({ code: 'connector_redirect_refused' });
    await egress.close();
  });
  it('stops a missing or non-boolean credential flag before any network call (SEC-9)', async () => {
    for (const bad of [undefined, null, 0, 1, 'yes', {}]) {
      expect(() => createEgress({ allowedPrivateHosts: '127.0.0.1', hasCredential: bad }), String(bad)).toThrow(expect.objectContaining({ code: 'connector_config_invalid' }));
      expect(() => checkUrl(createPolicy({ allowedPrivateHosts: '127.0.0.1', interfaces: {} }), fixture.url, { hasCredential: bad })).toThrow(expect.objectContaining({ code: 'connector_config_invalid' }));
    }
    expect(() => checkUrl(createPolicy({ interfaces: {} }), fixture.url)).toThrow(expect.objectContaining({ code: 'connector_config_invalid' }));
    expect(() => createEgress({ hasCredential: false, allowedPrivateHosts: null })).toThrow(expect.objectContaining({ code: 'connector_config_invalid' }));
    expect(fixture.state.requests).toHaveLength(0);
  });
  it('has no default for any security option: omitting each one throws before any network call', () => {
    const full = { hasCredential: false, allowedPrivateHosts: '', interfaces: {} };
    for (const field of ['hasCredential', 'allowedPrivateHosts']) {
      const { [field]: _omitted, ...rest } = full;
      expect(() => createEgress(rest), field).toThrow(expect.objectContaining({ code: 'connector_config_invalid' }));
      expect(() => createEgress({ ...rest, [field]: undefined }), field).toThrow(expect.objectContaining({ code: 'connector_config_invalid' }));
    }
    expect(() => createEgress()).toThrow(expect.objectContaining({ code: 'connector_config_invalid' }));
    expect(() => createPolicy({})).toThrow(expect.objectContaining({ code: 'connector_config_invalid' }));
    expect(fixture.state.requests).toHaveLength(0);
  });
  it('charges the bytes once on the guarded path: a 5 MiB answer passes, an over-limit one fails', async () => {
    const big = (mib) => [tool('big', { description: 'x'.repeat(Math.floor(mib * 1024 * 1024)) })];
    const egress = open({ allowedPrivateHosts: '127.0.0.1' });
    fixture.state.tools = big(5);
    const found = await listUpstreamTools(fixture.url, {}, { fetchImpl: egress.fetch, budget: { used: 0, exceeded: false } });
    expect(found.tools).toHaveLength(1);
    fixture.state.tools = big(9);
    await expect(listUpstreamTools(fixture.url, {}, { fetchImpl: egress.fetch, budget: { used: 0, exceeded: false } }))
      .rejects.toMatchObject({ code: 'connector_bound_exceeded' });
    await egress.close();
  });
  it('does not follow a redirect', async () => {
    fixture.state.mode = 'redirect';
    fixture.state.redirectTo = 'http://127.0.0.1:1/other';
    const egress = open({ allowedPrivateHosts: '127.0.0.1' });
    await expect(listUpstreamTools(fixture.url, {}, { fetchImpl: egress.fetch })).rejects.toMatchObject({ code: 'connector_redirect_refused' });
    expect(fixture.state.requests).toHaveLength(1);
    await egress.close();
  });
});
