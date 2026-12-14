import * as vscode from 'vscode';
import * as fs from 'fs';
import * as path from 'path';

/**
 * [ardb-sidebar-tree] 侧边栏精简视图（TreeDataProvider 版本）。
 *
 * 背景：registerWebviewViewProvider 在本环境注册成功但 resolveWebviewView
 * 从不被调用，视图始终显示“没有可提供视图数据的已注册数据提供程序”。
 * 改成 VS Code 原生 TreeDataProvider，不依赖 webview 解析流程。
 *
 * 方案 §6：侧边栏适合「快速瞥一眼」，宽度有限，放不下完整树。
 * 做法：只显示当前活跃路径，函数名保留末段，当前帧高亮。
 */
export class AsyncPathItem extends vscode.TreeItem {
    constructor(
        public readonly label: string,
        public readonly collapsibleState: vscode.TreeItemCollapsibleState,
        public readonly isActive: boolean,
        public readonly detailText: string,
    ) {
        super(label, collapsibleState);
        this.tooltip = detailText;
        this.description = detailText;
        if (isActive) {
            this.iconPath = new vscode.ThemeIcon('debug-stackframe-focused');
        } else if (label.startsWith('○')) {
            this.iconPath = new vscode.ThemeIcon('symbol-method');
        }
    }
}

export class AsyncTreeDataProvider implements vscode.TreeDataProvider<AsyncPathItem> {
    public static readonly viewType = 'ardbAsyncTree';

    private _onDidChangeTreeData = new vscode.EventEmitter<AsyncPathItem | undefined>();
    readonly onDidChangeTreeData = this._onDidChangeTreeData.event;

    private _nodes: any[] = [];
    private _process = '';
    private _emptyReason = 'Not debugging';

    /**
     * [ardb-shortname-fix] 只保留有意义的名字。
     *
     * Rust 的 async 函数符号形如 `a::b::foo::{async_fn#0}`，末段恒为
     * `{async_fn#0}`，直接取末段会得到一个无信息量的名字。
     * 规则：末段若是 {async_fn#N}/{async_block#N} 这类合成后缀，就往前再取一段。
     */
    private _shortName(func: string): string {
        if (!func) { return ''; }
        let s = func;
        const lt = s.indexOf('<');
        if (lt > 0) { s = s.slice(0, lt); }
        const parts = s.split('::').map((p) => p.trim()).filter(Boolean);
        if (!parts.length) { return s; }
        const isSynthetic = (seg: string): boolean =>
            /^\{(async_fn|async_block|closure|impl)\b/.test(seg)
            || /^\{impl#\d+\}$/.test(seg);
        for (let i = parts.length - 1; i >= 0; i--) {
            if (!isSynthetic(parts[i])) {
                return parts[i];
            }
        }
        return parts[parts.length - 1];
    }

    public getTreeItem(element: AsyncPathItem): vscode.TreeItem {
        return element;
    }

    public getChildren(element?: AsyncPathItem): vscode.ProviderResult<AsyncPathItem[]> {
        if (element) {
            return [];
        }
        if (!this._nodes.length) {
            return [new AsyncPathItem(this._emptyReason, vscode.TreeItemCollapsibleState.None, false, '')];
        }
        const out: AsyncPathItem[] = [];
        const head = this._process || 'kernel';
        const headPoll = this._nodes[0] && this._nodes[0].poll ? 'poll ' + this._nodes[0].poll : '';
        out.push(new AsyncPathItem(head, vscode.TreeItemCollapsibleState.None, false, headPoll));

        const lastIdx = this._nodes.length - 1;
        this._nodes.forEach((n, i) => {
            const name = this._shortName(n.func || '');
            const loc = n.file ? path.basename(n.file) + ':' + (n.line || 0) : '';
            const kind = n.type === 'async' ? 'async' : 'sync';
            const space = n.space === 'user' ? 'USER' : (n.space === 'kernel' ? 'KERN' : '');
            // [ardb-sidebar-core] 与编辑区面板一致，标注当前所在核
            const core = (n.thread_id !== undefined && n.thread_id !== null)
                ? `#${n.thread_id}` : '';
            const detail = [kind, space, core, loc].filter(Boolean).join(' · ');
            out.push(new AsyncPathItem(
                (i === lastIdx ? '● ' : '○ ') + name,
                vscode.TreeItemCollapsibleState.None,
                i === lastIdx,
                detail,
            ));
        });
        return out;
    }

    public update(snapshotPath: string): void {
        try {
            if (!fs.existsSync(snapshotPath)) {
                this._emptyReason = 'No snapshot yet';
                this._nodes = [];
                this._onDidChangeTreeData.fire(undefined);
                return;
            }
            const snap = JSON.parse(fs.readFileSync(snapshotPath, 'utf-8'));
            this._nodes = Array.isArray(snap.path) ? snap.path : [];
            this._process = snap.process_name || '';
            this._emptyReason = 'No active path';
        } catch {
            this._emptyReason = 'Snapshot read failed';
            this._nodes = [];
        }
        this._onDidChangeTreeData.fire(undefined);
    }

    public setEmpty(reason: string): void {
        this._nodes = [];
        this._emptyReason = reason;
        this._onDidChangeTreeData.fire(undefined);
    }
}
