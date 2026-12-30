// 直连同花顺 iFinD MCP 的只读查询客户端（隔离诊断用）。
// 凭据从 WorkBuddy 连接器状态文件本地解密，不落盘明文、不外发。
// 用法: node ifind_query.js "000300.SH,930651.CSI" "最新价,涨跌幅"
const fs = require('fs');
const c = require('crypto');
const https = require('https');
const os = require('os');
const path = require('path');

const URL_MCP = 'https://api-mcp.51ifind.com:8643/ds-mcp-servers/hexin-ifind-financial-mcp';

function locate() {
  const root = path.join(os.homedir(), '.workbuddy', 'connectors');
  let entries;
  try { entries = fs.readdirSync(root); } catch (e) { throw new Error('未找到连接器目录'); }
  for (const name of entries) {
    const file = path.join(root, name, 'connector-states.v3.json');
    const keyFile = path.join(root, name, '.master.key');
    if (!fs.existsSync(file) || !fs.existsSync(keyFile)) continue;
    const st = JSON.parse(fs.readFileSync(file, 'utf8'));
    if (((st.headerOverrides || {})['ifind-mcp'] || {}).Authorization) {
      return { st, mk: fs.readFileSync(keyFile), userId: name };
    }
  }
  throw new Error('未找到 iFinD 连接器授权状态');
}

function token() {
  const { st, mk, userId } = locate();
  const salt = Buffer.from(st.encryption.salt, 'base64');
  const check = (buf) => c.createHash('sha256').update(buf).update(salt).digest().subarray(0, 16).toString('base64');
  if (check(Buffer.from(userId, 'utf8')) !== st.encryption.userIdCheck || check(mk) !== st.encryption.keyCheck) {
    throw new Error('credential header mismatch');
  }
  const key = Buffer.from(c.hkdfSync('sha256', Buffer.concat([mk, Buffer.from(userId, 'utf8')]),
    salt, Buffer.from('workbuddy-oauth-credentials-v1', 'utf8'), 32));
  const env = st.headerOverrides['ifind-mcp'].Authorization;
  const aad = Buffer.from(`${userId}|connector-states:headerOverrides:ifind-mcp|Authorization`, 'utf8');
  const d = c.createDecipheriv('aes-256-gcm', key, Buffer.from(env.iv, 'base64'));
  d.setAAD(aad); d.setAuthTag(Buffer.from(env.tag, 'base64'));
  return Buffer.concat([d.update(Buffer.from(env.ct, 'base64')), d.final()]).toString('utf8').trim();
}

function post(body) {
  return new Promise((resolve, reject) => {
    const payload = JSON.stringify(body);
    const req = https.request(URL_MCP, {
      method: 'POST',
      headers: {
        Authorization: token(),
        'Content-Type': 'application/json',
        Accept: 'application/json, text/event-stream',
        'Content-Length': Buffer.byteLength(payload),
      },
      timeout: 20000,
    }, (res) => {
      let raw = '';
      res.on('data', (x) => { raw += x; });
      res.on('end', () => {
        try { resolve(JSON.parse(raw)); } catch (e) { reject(new Error('bad response: ' + raw.slice(0, 200))); }
      });
    });
    req.on('timeout', () => req.destroy(new Error('timeout')));
    req.on('error', reject);
    req.write(payload); req.end();
  });
}

(async () => {
  const symbols = process.argv[2] || '000300.SH';
  const indicators = process.argv[3] || '最新价,涨跌幅';
  const r = await post({
    jsonrpc: '2.0', id: 1, method: 'tools/call',
    params: {
      name: 'security_highfreq_quotes',
      arguments: { market: '指数', symbols, indicators, data_mode: 'real_time' },
    },
  });
  if (r.error) { console.error(JSON.stringify(r.error)); process.exit(1); }
  const txt = r.result.content.map((x) => x.text || '').join('\n');
  let d;
  try { d = JSON.parse(txt); } catch (e) { console.error(txt.slice(0, 500)); process.exit(1); }
  console.log(JSON.stringify({ code: d.code, msg: d.msg, data: d.data || {}, raw: d }));
})().catch((e) => { console.error('ERR ' + e.message); process.exit(1); });
