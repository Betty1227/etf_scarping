import React, {useState,useEffect} from "react";
import {useDataApp,MetricCard,DataComponent,DataTable,SortableItem,SortableRegion} from "../../data-app-public.jsx";
import "./dashboard.css";

const clock=s=>s?.slice(11,19) || "—";
const amount=n=>n==null?"—":Number(n).toLocaleString("zh-CN",{minimumFractionDigits:2,maximumFractionDigits:2,signDisplay:"exceptZero"});
const tone=n=>n>0?"etf-up":n<0?"etf-down":"";
const fields=[
  {field:"ETF名称",label:"产品",presentation:"identity",secondaryField:"ETF代码"},
  {field:"试算现差元",label:"预期现差 · 元",renderCell:v=><b className={tone(v)}>{amount(v)}</b>},
  {field:"跟踪指数名称",label:"跟踪指数",presentation:"identity",secondaryField:"跟踪指数代码"},
  {field:"涨跌幅小数",label:"指数涨跌幅",renderCell:v=>v==null?"—":<span className={tone(v)}>{(100*v).toFixed(4)}%</span>},
  {field:"昨日单位净值",label:"昨净值",renderCell:v=>v||"—"},
  {field:"IOPV候选值",label:"IOPV 候选",renderCell:v=>v||"—"},
  {field:"最小申赎单位",label:"申赎单位 · 份",renderCell:v=>v?Number(v).toLocaleString("zh-CN"):"—"},
  {field:"ETF行情时间",label:"ETF 时间",renderCell:clock},
  {field:"指数行情时间",label:"指数时间",renderCell:clock},
  {field:"状态",label:"状态 / 原因",renderCell:v=>v.startsWith("试算")?<span className="etf-good">试算</span>:<span className="etf-warn">{v}</span>}
];
const valid=r=>r.试算现差元!=null;
const sorter=[Math.abs,n=>n,n=>-n];
export function DashboardContent(){
  const {reviewedRows,visible}=useDataApp();
  const [mode,setMode]=useState(location.search.includes("live=1")?"live":"peak");
  const [playing,play]=useState(false),[data,setData]=useState(null),[error,fail]=useState(false);
  const [search,find]=useState(""),[scope,filter]=useState("全部"),[sort,order]=useState(0),[focus,select]=useState("");
  const [stamp,setStamp]=useState("");
  const live=mode==="live";
  useEffect(()=>{
    let active=true,busy=false;
    const load=async()=>{
      if(busy)return;busy=true;
      try{
        const res=await fetch("/api/frame?frame="+mode,{cache:"no-store",signal:AbortSignal.timeout(2600)});
        if(!res.ok)throw Error();
        const body=await res.json();
        if(!active)return;
        setData(body);fail(false);setStamp(new Date().toLocaleTimeString("zh-CN",{hour12:false}));
      }catch(e){if(active){fail(true);setData(null);play(false)}}
      finally{busy=false}
    };
    load();
    const timer=live?setInterval(load,3000):null;
    return ()=>{active=false;clearInterval(timer)};
  },[mode,live]);
  useEffect(()=>{
    if(!playing||!data||live)return;
    if(data.frame>=data.count-1){play(false);return}
    const id=setTimeout(()=>setMode(String(data.frame+1)),3000);
    return ()=>clearTimeout(id);
  },[playing,data,live]);
  function change(x){play(false);setData(null);fail(false);setStamp("");setMode(x)}
  const rows=data?.明细??(!live&&error?reviewedRows("etf"):[]);
  const matches=rows.filter(r=>[r.ETF代码,r.ETF名称,r.跟踪指数代码,r.跟踪指数名称].join(" ").toLowerCase().includes(search.trim().toLowerCase()));
  const good=matches.filter(valid),bad=matches.filter(x=>!valid(x));
  const view=matches.filter(r=>scope==="全部"||(scope==="待处理"?!valid(r):valid(r)&&(scope==="可试算"||(scope==="正值"?r.试算现差元>0:r.试算现差元<0))))
    .sort((a,b)=>Number(valid(b))-Number(valid(a))||sorter[sort](+b.试算现差元)-sorter[sort](+a.试算现差元)||a.ETF代码.localeCompare(b.ETF代码));
  const display=view.map(r=>({...r,试算现差元:valid(r)?+r.试算现差元:null,涨跌幅小数:valid(r)?+r.涨跌幅小数:null}));
  const pick=view.find(r=>r.ETF代码===focus);
  const metrics=[["pool","范围内 ETF",matches],["eligible","可试算",good],["issues","待处理",bad],["verified","正式实时",[]]];
  const stampData=data?.计算时间||rows[0]?.计算时间;
  return <div className="etf-board">
    <div className="etf-strip" data-reviewed-rows="">
      <div><strong>{live?"盘中试算":"历史回放"}</strong>　{stampData?.slice(0,10)}　{clock(stampData)}　{data?.时段}
      <small>{data?.预采?"预采清单 · ":""}名单日 {data?.名单日||rows[0]?.名单日||"—"}　页面更新 {stamp||"—"}　{live?("每 3 秒 · 采集"+(data?.采集线程||"待连接")):data?("采样 "+(data.frame+1)+" / "+data.count+" · "+({em:"东方财富",qq:"腾讯",ProxyError:"连接失败"}[data.批次]||data.批次)):""}</small></div>
      <div className="etf-tools">
        {!live&&<button onClick={()=>{if(playing)play(false);else{if(mode==="peak"||data?.frame===data?.count-1){setData(null);setMode("0")}play(true)}}}>{playing?"暂停":"每 3 秒回放"}</button>}
        {mode!=="peak"&&<button onClick={()=>change("peak")}>回放峰值</button>}
        {!live&&<button className="etf-main" onClick={()=>change("live")}>查看盘中试算</button>}
      </div>
    </div>
    <div className="etf-note">{error?(live?"采集未启动、已过期或连接中断。已清空试算，3 秒后重试。":"回放服务不可用，显示随附的历史快照。"):"东财 f441 的 IOPV 口径与独立时间未核实。现差按每个最小申赎单位计算，仅供试算。"}</div>
    <div className="etf-tools etf-search">
      <input type="search" aria-label="查找产品或指数" value={search} onChange={e=>find(e.target.value)} placeholder="搜索 ETF 或指数的代码、名称"/>
      <span>{rows.length ? "共 "+rows.length+" 只" : "暂无数据"}　{search&&"匹配 "+matches.length+" 只"}</span>
    </div>
    <SortableRegion id="etf-canvas" variant="canvas" columns={12} spacing="standard" label="现差监控" rows={[
      {id:"stats",kind:"metrics",label:"覆盖情况",items:metrics.map(m=>m[0])},{id:"detail",label:"产品明细",items:["quotes"]}]}>
    {metrics.map(([id,title,items])=>visible(id)&&<SortableItem id={id} key={id} label={title} kind="metric" span={3} minSpan={2}>
      <MetricCard id={id} title={title} queryId="etf" sourceRows={items} value={rows.length?String(items.length):"—"}/>
    </SortableItem>)}
    {visible("quotes")&&<SortableItem id="quotes" label="产品明细" kind="table" span={12} minSpan={6}>
      <DataComponent id="quotes" title="产品明细" kind="table" queryId="etf" sourceRows={view} displayRows={display}
        headerControls={<div className="etf-tools">
          <select aria-label="筛选现差" value={scope} onChange={e=>filter(e.target.value)}>{["全部","可试算","正值","负值","待处理"].map(x=><option key={x}>{x}</option>)}</select>
          <select aria-label="排序方式" value={sort} onChange={e=>order(+e.target.value)}>{["绝对值从大到小","现差从高到低","现差从低到高"].map((x,j)=><option key={x} value={j}>{x}</option>)}</select>
        </div>}>
        {pick&&<div className="etf-detail" data-reviewed-rows=""><button onClick={()=>select("")}>收起</button>
          <b>{pick.ETF代码}　{pick.ETF名称}　{pick.状态}</b>
          <p>{valid(pick)?"("+pick.指数最新+" ÷ "+pick.指数昨收+" × "+pick.昨日单位净值+" − "+pick.IOPV候选值+") × "+pick.最小申赎单位+" = "+amount(pick.试算现差元)+" 元":"暂不计算"}</p>
          清单 {pick.清单日期}　版本 {pick.清单版本}　净值日 {pick.净值日}　指数源 {pick.指数源||"—"}　指数接收 {clock(pick.指数接收时间)}　ETF 接收 {clock(pick.ETF接收时间)}
        </div>}
        <DataTable key={sort+scope+search} rows={display} columns={fields} caption="预期现差试算" rowKey="ETF代码" selectedRowKey={focus} onRowSelect={r=>select(r.ETF代码)} rowActionLabel={r=>"复核 "+r.ETF代码} searchable={false} compactNumbers={false}/>
      </DataComponent>
    </SortableItem>}
    </SortableRegion>
  </div>
}
