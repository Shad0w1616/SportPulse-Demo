const { test } = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");
const tick = () => new Promise(setImmediate);

function setup(handler) {
  const events = {};
  const requests = [];
  let loginClicks = 0;
  const el = () => ({ textContent:"", isConnected:true, disabled:false, attributes:{},
    classList:{toggle(){}}, handlers:{},
    setAttribute(key,value){this.attributes[key]=value;},
    addEventListener(event,callback){this.handlers[event]=callback;}
  });
  const window = {addEventListener(event, callback){events[event]=callback;},dispatchEvent(){}};
  const fetch = async (url, options) => {
    requests.push({url,options});
    const result = await handler(url,options,requests.length);
    return {ok:result.status<400,status:result.status,json:async()=>result.body};
  };
  vm.runInNewContext(fs.readFileSync(path.join(__dirname,"../app/dashboard_ui/subscriptions.js"),"utf8"),{
    window,fetch,el,queueMicrotask,CustomEvent:class{},document:{querySelector(){return {click(){loginClicks++;}};}}
  });
  return {store:window.SportsPulseSubscriptions,events,requests,el,loginClicks:()=>loginClicks};
}
const item = {id:7,kind:"team",target_id:42,name:"Тестовая команда"};

test("shared controls follow, unfollow and follow again without removing the row",async()=>{
  const state=setup(async(url,options)=> options.method==="GET" ? {status:200,body:{items:[]}} : options.method==="DELETE" ? {status:204} : {status:200,body:item});
  const first=state.store.button("team",42,item.name,state.el());
  const second=state.store.button("team",42,item.name,state.el());
  await tick();
  assert.equal(state.requests.length,1);
  assert.equal(first.textContent,"Подписаться");
  await first.handlers.click(); await tick();
  assert.equal(first.textContent,"Отписаться");
  assert.equal(second.textContent,"Отписаться");
  assert.deepEqual(JSON.parse(state.requests[1].options.body),{team_id:42});
  assert.equal(state.requests[1].options.headers["X-SportsPulse-CSRF"],"1");
  await second.handlers.click(); await tick();
  assert.equal(first.textContent,"Подписаться");
  assert.equal(second.textContent,"Подписаться");
  assert.equal(state.requests[2].options.method,"DELETE");
  assert.equal(state.requests[2].url,"/api/v1/me/subscriptions/7");
  await second.handlers.click(); await tick();
  assert.equal(second.textContent,"Отписаться");
});

test("loads subscriptions beyond the first page",async()=>{
  const state=setup(async(url)=>({status:200,body:{items:url.includes("offset=0") ? Array.from({length:100},(_,i)=>({...item,id:i+1,target_id:i+1})) : [{...item,id:101,target_id:101}]}}));
  await state.store.load();
  assert.equal(state.store.items().length,101);
  assert.equal(state.requests.length,2);
});

test("guest control opens login and does not change subscriptions",async()=>{
  const state=setup(async()=>({status:401}));
  const button=state.store.button("team",undefined,"Команда",state.el());
  await tick(); await button.handlers.click();
  assert.equal(state.loginClicks(),1);
  assert.equal(state.requests.length,1);
});

test("failed mutation retains the saved state and enables retry",async()=>{
  const state=setup(async(url,options)=>options.method==="GET" ? {status:200,body:{items:[item]}} : {status:503});
  const status=state.el();
  const button=state.store.button("team",42,item.name,status);
  await tick(); await button.handlers.click(); await tick();
  assert.equal(button.textContent,"Отписаться");
  assert.equal(button.disabled,false);
  assert.match(status.textContent,/Не удалось/);
});

test("double click does not send concurrent mutations",async()=>{
  let finish;
  const state=setup(async(url,options)=>options.method==="GET" ? {status:200,body:{items:[]}} : new Promise(resolve=>{finish=()=>resolve({status:200,body:item});}));
  const button=state.store.button("team",42,item.name,state.el()); await tick();
  const first=button.handlers.click(); const second=button.handlers.click(); await tick();
  assert.equal(state.requests.length,2);
  finish(); await Promise.all([first,second]);
});

test("late response from a previous account cannot repopulate subscriptions",async()=>{
  let finish;
  const state=setup(async()=>new Promise(resolve=>{finish=()=>resolve({status:200,body:{items:[item]}});}));
  const pending=state.store.load();
  state.events["sportspulse:account-changed"]();
  finish(); await pending;
  assert.equal(state.store.items().length,0);
});
