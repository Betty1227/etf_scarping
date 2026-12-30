// 调用国泰海通灵犀行情 Skill 取原始 JSON（保留 date_time 时标）。
// 用法：node lingxi_query.js SH000300,SZ399006
// 需先完成授权（node scripts/skill-entry.js authChecker check）。
const os = require("os");
const path = require("path");

const skill =
  process.env.LINGXI_SKILL_ENTRY ||
  path.join(
    os.homedir(),
    ".workbuddy/skills/lingxi-realtimemarketdata/scripts/skill-entry.js"
  );
const m = require(skill);

(async () => {
  const codes = process.argv[2];
  if (!codes) throw new Error("缺少代码");
  const args = m.mcpClient.parseKvArgs(["reduced_codes=" + codes]);
  const t0 = Date.now();
  const r = await m.mcpClient.callTool("market", "marketdata-tool", args);
  const t1 = Date.now();
  process.stdout.write(JSON.stringify({ t0, t1, r }));
})().catch((e) => {
  console.error(JSON.stringify({ error: e.message }));
  process.exit(1);
});
