#!/usr/bin/env node
/**
 * Connects Claude Code's stdio to the GitHub MCP service (ac-github.socket).
 *
 * Runs in the agent's account and holds no credential. It names the run, adds
 * the cost footer to posts (the usage records belong to this account) and
 * otherwise passes messages through unchanged.
 */
'use strict';
const net = require('net');
const { execFileSync } = require('child_process');

const SOCKET = process.env.AC_GITHUB_SOCKET || '/run/ac-github.sock';
const COST = process.env.AC_BOT_COST || `${__dirname}/bot-cost.py`;
const POSTS = {
    comment_on_issue: a => ['issue_comment', `issue:${a.issue_number}`],
    create_pr_review: a => ['pr_review', `pr:${a.pr_number}`],
    create_pull_request: a => ['pr_description', `pr:branch-${a.head}`],
    comment_on_discussion: a => ['discussion_comment', `discussion:${a.discussion_id}`],
};
const posted = new Map();  // request id -> cost record waiting for the post's address

function outgoing(line) {
    let m; try { m = JSON.parse(line); } catch { return line; }
    const args = m && m.method === 'tools/call' && m.params && m.params.arguments;
    const post = args && typeof args.body === 'string' && Object.hasOwn(POSTS, m.params.name) && POSTS[m.params.name](args);
    if (!post) return line;
    try {
        args.body = execFileSync(COST, ['wrap', '--kind', post[0], '--target', post[1], '--body', '-'],
            { input: args.body, encoding: 'utf8', stdio: ['pipe', 'pipe', 'ignore'] });
        posted.set(m.id, post[1]);
    } catch { /* a post never fails because of its cost footer */ }
    return JSON.stringify(m);
}

function incoming(line) {
    let m; try { m = JSON.parse(line); } catch { return; }
    if (!m || !posted.has(m.id)) return;
    const target = posted.get(m.id);
    posted.delete(m.id);
    try {
        const url = !m.result.isError && JSON.parse(m.result.content[0].text).url;
        if (url) execFileSync(COST, ['backfill-url', '--target', target, '--url', url], { stdio: 'ignore' });
    } catch { /* the record stays without its address */ }
}

function lines(stream, each) {
    let buf = '';
    stream.setEncoding('utf8');
    stream.on('data', chunk => {
        buf += chunk;
        for (let i; (i = buf.indexOf('\n')) !== -1; buf = buf.slice(i + 1)) each(buf.slice(0, i));
    });
}

const sock = net.connect({ path: SOCKET, allowHalfOpen: true }, () => {
    sock.write(JSON.stringify({ context: { trace_id: process.env.AETHER_TRACE_ID, traceparent: process.env.TRACEPARENT } }) + '\n');
    lines(process.stdin, line => sock.write(outgoing(line) + '\n'));
    process.stdin.on('end', () => sock.end());
});
lines(sock, line => { process.stdout.write(line + '\n'); incoming(line); });
sock.on('end', () => { sock.end(); process.stdin.destroy(); });
sock.on('error', e => { process.stderr.write(`github-mcp-relay: ${e.message}\n`); process.exit(1); });
