const test = require("node:test");
const assert = require("node:assert/strict");
const {compare, limits} = require("../codelet/web/static/activity-metrics.js");
const {SessionDelivery} = require("../codelet/web/static/delivery.js");

test("model bands, failure denominators and unknown cache counters", () => {
  const a = {model:"model", input_tokens:5000, cost_usd:0.01, cost_source:"provider",
    cache_reported:true, cache_read_tokens:1000, ttft_ms:5, latency_ms:50};
  const [group, large, other] = compare([a, {...a,cache_read_tokens:0,latency_ms:100},
    {...a,cache_reported:false,cost_usd:null,ttft_ms:null},
    {...a,kind:"model_error"}, {...a,input_tokens:20000}, {...a,model:"other"}]);
  assert.equal(group.cache, 0.1);
  assert.equal(group.ok,3);
  assert.equal(group.n,4);
  assert.equal(group.first,5);
  assert.equal(group.p95,100);
  assert.equal(group.cost,0.01);
  assert.equal(group.basis,"partial");
  assert.equal(large.band,"16k+");
  assert.equal(other.model,"other");
});

test("budgets never interpret unknown prices as billed amounts", () => {
  const data = {session:{input_tokens:32,output_tokens:8,cost_usd:3,cost_basis:"none"},
    today:{input_tokens:300,output_tokens:1,cost_usd:1,cost_basis:"estimate"}};
  assert.deepEqual(limits(data,{}),[]);
  assert.deepEqual(limits(data,{sessionTokens:"40",todayTokens:500,todayCost:1,sessionCost:1}),
    ["sessionTokens","todayCost"]);
  assert.deepEqual(limits({...data,today:null},{todayTokens:1}),[]);
});

test("only explicit text continuation includes a tool restriction", () => {
  const delivery = new SessionDelivery();
  const frames = [];
  const item = {sessionId:"sid",workspace:"ws",text:"continue",attachments:[]};
  delivery.transmit({...item,id:"first"},"sid","ws",frame=>frames.push(frame));
  delivery.transmit({...item,id:"second",textOnly:true},"sid","ws",frame=>frames.push(frame));
  assert.equal(frames[0].text_only,undefined);
  assert.equal(frames[1].text_only,true);
});
