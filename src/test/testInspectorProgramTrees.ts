// Exercise the real panel's snapshot handler without a VS Code window.
import { strict as assert } from 'assert';
const modules = require('module');
const original = modules._load;
modules._load = function (id: string, ...args: any[]) {
    if (id === 'vscode') return { window: { showInformationMessage() {} } };
    return original.call(this, id, ...args);
};
const { AsyncInspectorPanel } = require('../webview/asyncInspectorPanel');
modules._load = original;

async function test() {
    const panel = Object.create(AsyncInspectorPanel.prototype);
    let trees: any[] = [];
    panel._programTrees = new Map();
    panel._panel = { webview: { postMessage: (m: any) => { trees = m.treeData; } } };
    async function stop(program: string, ...names: string[]) {
        const path = names.map((func, i) => ({func, type: 'async', cid: i + 1, poll: 1}));
        panel._debugSession = { customRequest: async () => ({
            snapshot: { thread_id: 1, program, path, no_async: !path.length },
        }) };
        await panel.handleSnapshot();
    }
    await stop('user', 'parent', 'reader');
    await stop('kernel');
    assert.equal(trees.length, 0);
    await stop('kernel', 'syscall');
    assert.equal(trees[0].func, 'syscall');
    assert.equal(trees[0].children.length, 0);
    await stop('user', 'parent');
    assert.equal(trees[0].children[0].func, 'reader');
    await stop('other', 'otherParent');
    assert.equal(trees[0].func, 'otherParent');
    panel.clearTree();
    await stop('user', 'parent');
    assert.equal(trees[0].children.length, 0);
}
test().catch(error => { console.error(error); process.exitCode = 1; });
