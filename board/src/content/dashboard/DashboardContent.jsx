import React, {useState,useEffect,useRef} from "react";
import {useDataApp,MetricCard,DataComponent,DataTable,SortableItem,SortableRegion} from "../../data-app-public.jsx";
import "./dashboard.css";

const clock=s=>s?.slice(11,19) || "—";
const amount=n=>n==null?"—":Number(n).toLocaleString("zh-CN",{minimumFractionDigits:2,maximumFractionDigits:2,signDisplay:"exceptZero"});
const tone=n=>n>0?"etf-up":n<0?"etf-down":"";
const source=s=>({sina:"新浪",qq:"腾讯",em:"东财"}[s]||"—");
const age=n=>n==null?"—":n.toFixed(1)+" 秒";
const fields=[
  {field:"ETF名称",label:"产品",presentation:"identity",secondaryField:"ETF代码"},
  {field:"试算现差元",label:"预期现差 · 元",renderCell:v=><b className={tone(v)}>{amount(v)}</b>},
  {field:"状态",label:"状态 / 原因",renderCell:v=>v==="近实时试算"||v==="正式实时"?<span className="etf-good">{v}</span>:<span className="etf-warn">{v}</span>},
  {field:"估值源",label:"估值来源",renderCell:source},
  {field:"ETF年龄秒",label:"估值侧延迟",renderCell:age},
  {field:"指数源",label:"指数来源",renderCell:source},
  {field:"指数年龄秒",label:"指数延迟",renderCell:age},
  {field:"跟踪指数名称",label:"跟踪指数",presentation:"identity",secondaryField:"跟踪指数代码"},
  {field:"涨跌幅小数",label:"指数涨跌幅",renderCell:v=>v==null?"—":<span className={tone(v)}>{(100*v).toFixed(4)}%</span>},
  {field:"昨日单位净值",label:"昨净值",renderCell:v=>v||"—"},
  {field:"IOPV候选值",label:"IOPV 候选",renderCell:v=>v||"—"},
  {field:"最小申赎单位",label:"申赎单位 · 份",renderCell:v=>v?Number(v).toLocaleString("zh-CN"):"—"},
  {field:"ETF行情时间",label:"估值侧时间",renderCell:clock},
  {field:"指数行情时间",label:"指数时间",renderCell:clock},

];
const tiers=["正式实时","近实时试算","延迟试算","暂不可用"];
const valid=r=>r.试算现差元!=null;
const sorter=[Math.abs,n=>n,n=>-n];
export function DashboardContent(){
  const {reviewedRows,visible}=useDataApp();
  const [mode,setMode]=useState("auto");
  const [paused,pause]=useState(false),[data,setData]=useState(null),[error,fail]=useState(false);
  const cursor=useRef(0);
  const [search,find]=useState(""),[scope,filter]=useState("全部"),[sort,order]=useState(0),[focus,select]=useState("");
  const [stamp,setStamp]=useState("");
  const auto=mode==="auto";
  const live=data?.展示==="盘中试算";
  const replay=data?.frame>=0;
  const label=data?.展示||(error?"连接中断":data?"历史回放":"连接中");
  useEffect(()=>{
    if(paused)return;
    let active=true,timer;
    const load=async()=>{
      const start=performance.now();
      let delay=3000;
      try{
        const res=await fetch("/api/frame?frame="+(auto?cursor.current+"&auto=1":mode),{cache:"no-store",signal:AbortSignal.timeout(2600)});
        if(!res.ok)throw Error();
        const body=await res.json();
        if(!active)return;
        if(auto)cursor.current=body.frame>=0?(body.frame+1)%Math.max(1,body.count):0;
        if(body.展示==="盘中试算"){
          const elapsed=Date.parse(body.检查时间)-Date.parse(body.计算时间);
          // Aim just after the next atomic publish. A stopped publisher must not cause a busy loop.
          if(elapsed>=0&&elapsed<3000)delay=Math.max(400,3300-elapsed);
        }
        setData(body);fail(false);setStamp(new Date().toLocaleTimeString("zh-CN",{hour12:false,timeZone:"Asia/Shanghai"}));
      }catch(e){if(active){fail(true);setData(null);setStamp("")}}
      finally{if(active&&auto)timer=setTimeout(load,Math.max(250,delay-(performance.now()-start)))}
    };
    load();
    return ()=>{active=false;clearTimeout(timer)};
  },[mode,auto,paused]);
  function change(x){pause(false);cursor.current=0;setData(null);fail(false);setStamp("");setMode(x)}
  const dual=data?.行情模式==="双源试算";
  const rows=(data?.明细??(!auto&&error?reviewedRows("etf"):[])).map(r=>dual?r:{...r,估值源:r.估值源||(r.IOPV候选值?"em":null),
    ETF年龄秒:r.ETF行情时间?(Date.parse(r.计算时间)-Date.parse(r.ETF行情时间))/1000:null,
    指数年龄秒:r.指数行情时间?(Date.parse(r.计算时间)-Date.parse(r.指数行情时间))/1000:null});
  const [tier,setTier]=useState("全部等级");
  const level=r=>r.等级||(!valid(r)?"暂不可用":Math.max(r.ETF年龄秒,r.指数年龄秒)>10?"延迟试算":"近实时试算");
  const scopes=["全部","可试算","正值","负值","待处理",...(dual?["两路时间均在 3 秒内"]:[])];
  const selected=scopes.includes(scope)?scope:"全部";
  const matches=rows.filter(r=>[r.ETF代码,r.ETF名称,r.跟踪指数代码,r.跟踪指数名称].join(" ").toLowerCase().includes(search.trim().toLowerCase()));
  const good=matches.filter(valid),bad=matches.filter(x=>!valid(x));
  const view=matches.filter(r=>!dual||tier==="全部等级"||level(r)===tier).filter(r=>selected==="全部"||(selected==="待处理"?!valid(r):selected==="两路时间均在 3 秒内"?r.两路三秒内:valid(r)&&(selected==="可试算"||(selected==="正值"?r.试算现差元>0:r.试算现差元<0))))
    .sort((a,b)=>(dual?tiers.indexOf(level(a))-tiers.indexOf(level(b)):0)||Number(valid(b))-Number(valid(a))||sorter[sort](+b.试算现差元)-sorter[sort](+a.试算现差元)||a.ETF代码.localeCompare(b.ETF代码));
  const display=view.map(r=>({...r,状态:dual&&valid(r)?level(r):r.状态,试算现差元:valid(r)?+r.试算现差元:null,涨跌幅小数:valid(r)?+r.涨跌幅小数:null}));
  const pick=view.find(r=>r.ETF代码===focus);
  const recent=good.filter(r=>r.两路三秒内);
  const metrics=[["pool","范围内 ETF",matches],["eligible","可试算",good],["issues","待处理",bad],["verified","正式实时",[]]];
  const stampData=data?.计算时间||rows[0]?.计算时间;
  return <div className="etf-board">
    <div className="etf-strip" data-reviewed-rows="">
      <div><strong>{label}</strong>　{stampData?.slice(0,10)}　{clock(stampData)}　{data?.时段}
      <small>{data?.预采?"预采清单 · ":""}名单日 {data?.名单日||rows[0]?.名单日||"—"}　页面更新 {stamp||"—"}　{live?("每 3 秒 · 采集"+(data?.采集线程||"待连接")):replay&&auto?(data.count>1?((paused?"已暂停":"每 3 秒循环")+" · "+(data.frame+1)+" / "+data.count):"单帧快照"):dual?"历史快照":data?("采样 "+(data.frame+1)+" / "+data.count+" · "+({em:"东方财富",qq:"腾讯",ProxyError:"连接失败"}[data.批次]||data.批次)):""}</small></div>
      <div className="etf-tools">
        {auto&&replay&&data.count>1&&<button onClick={()=>pause(!paused)}>{paused?"继续回放":"暂停回放"}</button>}
        {auto&&<button onClick={()=>change("peak")}>查看历史峰值</button>}
        {(!auto||paused)&&<button className="etf-main" onClick={()=>change("auto")}>恢复自动切换</button>}
      </div>
    </div>
    {dual&&<div className="etf-health" data-reviewed-rows="">
      {data.采集范围&&<b>{data.采集范围}</b>}
      <span>检查时两路时间均在 3 秒内 <strong>{recent.length} / {matches.length}</strong></span>
      <span>采用腾讯估值的试算 <strong>{good.filter(r=>r.估值源==="qq").length}</strong></span>
      {live&&Object.entries(data.分源状态||{}).map(([k,v])=><span key={k}>{source(k)} <b className={v==="正常"?"":"etf-warn"}>{v}</b></span>)}
      <span>时效检查 {clock(data.检查时间)}</span>
      {live&&<span>本次取数距计算 {age((Date.parse(data.检查时间)-Date.parse(data.计算时间))/1000)}</span>}
    </div>}
    <div className="etf-note" data-reviewed-rows="">{error?(auto?"采集未启动、已过期或连接中断。已清空试算，3 秒后重试。":"回放服务不可用，显示随附的历史快照。"):data?.展示==="开盘等待"?"等待开盘，每 3 秒检查交易状态。":dual?`近实时试算两路均在 10 秒内。延迟试算仅用指数时刻或之前 5 秒内的同期估值，两路均不超过 30 秒。腾讯估值仅有 ETF 行情时刻，IOPV 口径待核。`:live?"等待当日行情与申赎清单。":"东财 f441 的 IOPV 口径与独立时间未核实。现差按每个最小申赎单位计算，仅供试算。"}</div>
    <div className="etf-tools etf-search">
      <input type="search" aria-label="查找产品或指数" value={search} onChange={e=>find(e.target.value)} placeholder="搜索 ETF 或指数的代码、名称"/>
      <span>{rows.length ? "共 "+rows.length+" 只" : "暂无数据"}　{search&&"匹配 "+matches.length+" 只"}</span>
    </div>
    {dual&&<div className="etf-tools etf-tiers" data-reviewed-rows="" role="group" aria-label="行情等级">
      {["全部等级",...tiers].map(t=><button key={t} aria-pressed={tier===t} onClick={()=>{setTier(t);filter("全部");select("")}}>{t} <b>{t==="全部等级"?matches.length:matches.filter(r=>level(r)===t).length}</b></button>)}
      <small>{data.分级采集?"各等级独立排序":"此快照未启用延迟采集"} · 当前显示 {view.length} 只</small>
    </div>}
    <SortableRegion id="etf-canvas" variant="canvas" columns={12} spacing="standard" label="现差监控" rows={[
      {id:"stats",kind:"metrics",label:"覆盖情况",items:metrics.map(m=>m[0])},{id:"detail",label:"产品明细",items:["quotes"]}]}>
    {metrics.map(([id,title,items])=>visible(id)&&<SortableItem id={id} key={id} label={title} kind="metric" span={3} minSpan={2}>
      <MetricCard id={id} title={title} queryId="etf" sourceRows={items} value={rows.length?String(items.length):"—"}/>
    </SortableItem>)}
    {visible("quotes")&&<SortableItem id="quotes" label="产品明细" kind="table" span={12} minSpan={6}>
      <DataComponent id="quotes" title="产品明细" kind="table" queryId="etf" sourceRows={view} displayRows={display}
        headerControls={<div className="etf-tools">
          <select aria-label="筛选现差" value={selected} onChange={e=>filter(e.target.value)}>{scopes.map(x=><option key={x}>{x}</option>)}</select>
          <select aria-label="排序方式" value={sort} onChange={e=>order(+e.target.value)}>{["绝对值从大到小","现差从高到低","现差从低到高"].map((x,j)=><option key={x} value={j}>{x}</option>)}</select>
        </div>}>
        {pick&&<div className="etf-detail" data-reviewed-rows=""><button onClick={()=>select("")}>收起</button>
          <b>{pick.ETF代码}　{pick.ETF名称}　{pick.状态}</b>
          <p>{valid(pick)?"("+pick.指数最新+" ÷ "+pick.指数昨收+" × "+pick.昨日单位净值+" − "+pick.IOPV候选值+") × "+pick.最小申赎单位+" = "+amount(pick.试算现差元)+" 元":"暂不计算"}</p>
          清单 {pick.清单日期}　版本 {pick.清单版本}　净值日 {pick.净值日}　估值源 {source(pick.估值源)}　{pick.估值时标||"IOPV 独立时刻未核"}　指数源 {source(pick.指数源)}　指数接收 {clock(pick.指数接收时间)}　估值接收 {clock(pick.ETF接收时间)}　两路时差 {age(pick.时差秒)}
        </div>}
        {rows.length>0&&!view.length&&<p className="etf-note" role="status">当前没有符合筛选条件的产品。</p>}
        <DataTable key={tier+sort+scope+search} rows={display} columns={fields} caption="预期现差试算" rowKey="ETF代码" selectedRowKey={focus} onRowSelect={r=>select(r.ETF代码)} rowActionLabel={r=>"复核 "+r.ETF代码} searchable={false} compactNumbers={false}/>
      </DataComponent>
    </SortableItem>}
    </SortableRegion>
  </div>
}
