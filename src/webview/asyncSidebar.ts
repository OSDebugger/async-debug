import * as vscode from 'vscode';
import * as fs from 'fs';
import * as path from 'path';

/**
 * [ardb-sidebar] 侧边栏精简视图（Webview 实现）。
 *
 * [ardb-sidebar-unused] 当前未被引用，侧边栏实际由 asyncSidebarTree.ts
 * 的 TreeDataProvider 提供。
 *
 * 保留原因：本环境下 registerWebviewViewProvider 注册成功但
 * resolveWebviewView 从不被回调，视图始终提示"没有可提供视图数据的已注册
 * 数据提供程序"，因此改用 TreeDataProvider。但在其他环境（非 Remote-WSL
 * 的本地 VS Code 等）webview 版可能正常工作，且表达能力更强（样式、点击
 * 跳转完整面板），故保留实现备查。
 *
 * 若要重新启用：在 extension.ts 中注册本类，并把 package.json 的
 * views.*[].id 改成与 AsyncSidebarProvider.viewType 一致。
 *
 * 方案 §6：侧边栏适合「快速瞥一眼」，宽度有限，放不下完整树。
 * 做法：只显示当前活跃路径，只保留函数名末段和行号，
 * 更浅的层级折叠成一行。点击任意位置跳到编辑区的完整面板。
 */
export class AsyncSidebarProvider implements vscode.WebviewViewProvider {
    public static readonly viewType = 'ardbAsyncTreeView';

    private _view?: vscode.WebviewView;
    private _lastPath: any[] = [];
    private _lastProcess = '';

    constructor(
        private readonly _extensionUri: vscode.Uri,
        private readonly _openFullPanel: () => void,
    ) { }

    public resolveWebviewView(
        webviewView: vscode.WebviewView,
        _context: vscode.WebviewViewResolveContext,
        _token: vscode.CancellationToken,
    ): void {
        this._view = webviewView;
        webviewView.webview.options = { enableScripts: true };
        webviewView.webview.html = this._render();

        webviewView.webview.onDidReceiveMessage((msg: any) => {
            if (msg && msg.command === 'openFull') {
                this._openFullPanel();
            }
        });
    }

    /** 调试停止时由扩展调用，更新侧边栏内容。 */
    public update(snapshotPath: string): void {
        if (!this._view) {
            return;
        }
        try {
            if (!fs.existsSync(snapshotPath)) {
                return;
            }
            const snap = JSON.parse(fs.readFileSync(snapshotPath, 'utf-8'));
            this._lastPath = Array.isArray(snap.path) ? snap.path : [];
            this._lastProcess = snap.process_name || '';
        } catch {
            return;
        }
        this._view.webview.html = this._render();
    }

    /** 只保留函数名末段，去掉泛型。 */
    private _shortName(func: string): string {
        if (!func) { return ''; }
        let s = func;
        const lt = s.indexOf('<');
        if (lt > 0) { s = s.slice(0, lt); }
        const parts = s.split('::').filter(Boolean);
        return parts.length ? parts[parts.length - 1] : s;
    }

    private _esc(s: string): string {
        return String(s).replace(/[&<>"]/g, (c) =>
            ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;' } as any)[c]);
    }

    private _render(): string {
        const nodes = this._lastPath.map((n: any) => ({
            type: n.type || 'async',
            name: this._shortName(n.func || ''),
            file: n.file || '',
            line: n.line || 0,
            poll: n.poll || 0,
        }));
        const proc = this._lastProcess || 'kernel';
        const head = nodes.length && nodes[0].poll ? `Poll: ${nodes[0].poll}` : '';

        if (!nodes.length) {
            return this._html('<div class="empty">No active path.<br>Start debugging, then press F5.</div>', proc, head);
        }

        const rows: string[] = [];
        const deepest = nodes[nodes.length - 1];
        for (let i = 0; i < nodes.length - 1; i++) {
            const n = nodes[i];
            const loc = n.file ? `${path.basename(n.file)}:${n.line}` : '';
            rows.push(`<div class="row dim">\u25b8 ${this._esc(n.name)}${loc ? `<span class="loc">${this._esc(loc)}</span>` : ''}</div>`);
        }
        const dloc = deepest.file ? `${path.basename(deepest.file)}:${deepest.line}` : '';
        rows.push(`<div class="row active">${this._esc(deepest.name)}${dloc ? `<span class="loc">${this._esc(dloc)}</span>` : ''}</div>`);

        return this._html(rows.join('\n'), proc, head);
    }

    private _html(body: string, proc: string, head: string): string {
        return `<!DOCTYPE html>
<html><head><meta charset="utf-8">
<style>
  body { font-family: var(--vscode-font-family); font-size: 12px; padding: 8px; color: var(--vscode-foreground); }
  .proc { font-weight: 600; margin-bottom: 6px; display: flex; justify-content: space-between; }
  .proc .poll { opacity: .6; font-weight: 400; font-size: 11px; }
  .row { padding: 3px 4px; border-radius: 3px; line-height: 1.5; word-break: break-all; }
  .row.dim { opacity: .55; }
  .row.active { background: var(--vscode-list-activeSelectionBackground, rgba(255,255,255,.08)); font-weight: 600; }
  .loc { display: block; opacity: .6; font-size: 10.5px; margin-top: 1px; }
  .empty { opacity: .6; padding: 12px 4px; line-height: 1.6; }
  .link { margin-top: 10px; font-size: 11px; opacity: .75; cursor: pointer; text-decoration: underline; }
  .link:hover { opacity: 1; }
</style></head>
<body>
  <div class="proc"><span>${this._esc(proc)}</span><span class="poll">${this._esc(head)}</span></div>
  ${body}
  <div class="link" id="open">Open full view</div>
  <script>
    const vscode = acquireVsCodeApi();
    document.getElementById('open').addEventListener('click', () => {
      vscode.postMessage({ command: 'openFull' });
    });
  </script>
</body></html>`;
    }
}
