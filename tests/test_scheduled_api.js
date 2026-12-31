// 排程接口（api/scheduled.js 新增、取消）離線測試（2026-12-31，HQ 待辦分組第 6 份，RCF-319）
// 假 GitHub：接住 https.request，連到 api.github.com 以外就失敗；不連外、不發文、不讀密鑰。
// 用法：node --test tests/test_scheduled_api.js（雲端那支只跑 Python 自測，本檔在本機跑）
// 故意改壞 api/scheduled.js 的 7 處（時間、字數、篇數、狀態、取消、衝突）都抓得到，2026-12-31 實測。
const test=require('node:test'),assert=require('node:assert'),https=require('https'),{EventEmitter}=require('events');
process.env.GITHUB_SCHEDULE_TOKEN='fake';
let store,putStatus,calls;
https.request=(o,cb)=>{const q=new EventEmitter();let b='';q.write=x=>b+=x;q.end=()=>{assert.equal(o.hostname,'api.github.com');calls.push(o.method);
 const r=new EventEmitter();let out={};r.statusCode=200;
 if(o.method==='GET')out={sha:'s1',content:Buffer.from(JSON.stringify(store)).toString('base64')};
 else{r.statusCode=putStatus;if(putStatus===200)store=JSON.parse(Buffer.from(JSON.parse(b).content,'base64'));}
 setImmediate(()=>{cb(r);r.emit('data',JSON.stringify(out));r.emit('end');});};return q;};
const h=require('../api/scheduled.js');
const run=async(method,body,headers={})=>{let s=200,j;const res={status(c){s=c;return this},json(x){j=x;return this},setHeader(){},end(){return this}};
 await h({method,body,query:{},headers:{host:'x.test','content-type':'application/json',...headers}},res);return{s,j}};
const later=()=>new Date(Date.now()+3600e3).toISOString();
const reset=()=>{store=[{id:'p1',status:'pending',scheduled_at:later(),created_at:later()},{id:'p2',status:'in_progress',scheduled_at:later(),created_at:later()},{id:'p3',status:'published',scheduled_at:later(),created_at:later()}];putStatus=200;calls=[]};
test('新增串文：寫進佇列、狀態待發',async()=>{reset();const r=await run('POST',{type:'thread',posts:[{content:' 甲 '},{content:'乙'}],scheduled_at:later()});assert.equal(r.s,200);assert.equal(store.length,4);assert.equal(store[3].status,'pending');assert.equal(store[3].posts[0].content,'甲')});
for(const[n,b]of[['沒時間',{content:'a'}],['20 分內',{content:'a',scheduled_at:new Date(Date.now()+6e4).toISOString()}],['空內容',{scheduled_at:later()}],['11 格',{type:'thread',posts:Array(11).fill({content:'a'}),scheduled_at:later()}],['501 字',{content:'字'.repeat(501),scheduled_at:later()}]])
 test('擋下不寫入：'+n,async()=>{reset();const r=await run('POST',b);assert.equal(r.s,400);assert.ok(!calls.includes('PUT'))});
test('取消待發',async()=>{reset();const r=await run('DELETE',{id:'p1'});assert.equal(r.s,200);assert.equal(store[0].status,'cancelled')});
for(const[id,s]of[['p2',409],['p3',400],['無',404]])test('不能取消：'+id,async()=>{reset();const r=await run('DELETE',{id});assert.equal(r.s,s);assert.ok(!calls.includes('PUT'))});
test('寫入衝突回 409',async()=>{reset();putStatus=409;const r=await run('POST',{content:'a',scheduled_at:later()});assert.equal(r.s,409)});
test('別站送來擋 403',async()=>{reset();const r=await run('POST',{content:'a',scheduled_at:later()},{origin:'https://evil.test'});assert.equal(r.s,403);assert.equal(calls.length,0)});
