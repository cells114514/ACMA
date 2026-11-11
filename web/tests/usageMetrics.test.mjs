import test from 'node:test';
import assert from 'node:assert/strict';
import {createElement} from 'react';
import {renderToStaticMarkup} from 'react-dom/server';
import {UsageMetrics} from '../src/UsageMetrics.ts';

const bucket=rate=>({input_tokens:100,output_tokens:10,total_tokens:110,cached_input_tokens:100*rate,cache_measured_input_tokens:100,cache_measured_calls:1,model_calls:1,cache_hit_rate:rate});
test('cache rates use separate buckets while token total stays combined',()=>{
 const text=renderToStaticMarkup(createElement(UsageMetrics,{usage:{...bucket(.5),total_tokens:220,main_task:bucket(.9),skill_learning:bucket(.04)}}));
 assert.match(text,/主任务命中率 90\.0%/);assert.match(text,/技能整理命中率 4\.0%/);
 assert.match(text,/累计 220 token/);assert.doesNotMatch(text,/50\.0%/);
});
test('missing or unmeasured category is unknown rather than zero or combined rate',()=>{
 const text=renderToStaticMarkup(createElement(UsageMetrics,{usage:{...bucket(.9),main_task:{...bucket(0),cache_hit_rate:null}}}));
 assert.match(text,/主任务命中率 —/);assert.match(text,/技能整理命中率 —/);assert.doesNotMatch(text,/90\.0%/);
});
