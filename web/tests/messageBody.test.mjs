import test from 'node:test';
import assert from 'node:assert/strict';
import {createElement} from 'react';
import {renderToStaticMarkup} from 'react-dom/server';
import {MessageBody} from '../src/MessageBody.ts';

const render=text=>renderToStaticMarkup(createElement(MessageBody,{text}));

test('conversation body renders headings, emphasis, lists and quotations',()=>{
 const html=render('## 结果\n\n**完成**，保留 `ABC`。\n\n1. 打开\n2. 保存\n\n> 已核对');
 assert.match(html,/<h2>结果<\/h2>/);assert.match(html,/<strong>完成<\/strong>/);
 assert.match(html,/<ol>/);assert.match(html,/<blockquote>/);assert.match(html,/<code>ABC<\/code>/);
});

test('GFM tables, task lists, strikethrough and automatic links render',()=>{
 const html=render('|项目|结果|\n|---|---|\n|截图|通过|\n\n- [x] 已完成\n\n~~旧内容~~\n\nhttps://example.com');
 assert.match(html,/class="message-table"/);assert.match(html,/<table>/);assert.match(html,/<td>通过<\/td>/);
 assert.match(html,/type="checkbox"/);assert.match(html,/disabled=""/);assert.match(html,/<del>旧内容<\/del>/);
 assert.match(html,/href="https:\/\/example.com"/);assert.match(html,/rel="noopener noreferrer"/);
});

test('code blocks preserve literal content and language without executing markup',()=>{
 const html=render('```html\n<script>alert(1)</script>\n```');
 assert.match(html,/<pre><code class="language-html">/);
 assert.match(html,/&lt;script&gt;alert\(1\)&lt;\/script&gt;/);assert.doesNotMatch(html,/<script>/);
});

test('raw HTML and active URL schemes are not executable',()=>{
 const html=render('<script>alert(1)</script>\n\n<img src="x" onerror="alert(1)">\n\n[点此](javascript:alert%281%29)');
 assert.doesNotMatch(html,/<script|onerror|javascript:/i);
});

test('only registered local image routes render inline; normal attachments stay separate',()=>{
 const id='a'.repeat(32),local=render(`![桌面](/api/artifacts/${id})`);
 assert.match(local,new RegExp(`src="/api/artifacts/${id}"`));assert.match(local,/alt="桌面"/);
 const remote=render('![远程图](https://example.com/track.png)');
 assert.doesNotMatch(remote,/<img|src=/);assert.match(remote,/远程图/);
});
