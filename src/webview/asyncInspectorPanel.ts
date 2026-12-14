import * as vscode from 'vscode';
import { SnapshotData } from '../gdbDebugSession';

/**
 * Async Inspector Panel - Webview for displaying async execution trees
 */
export class AsyncInspectorPanel {
    public static currentPanel: AsyncInspectorPanel | undefined;
    private readonly _panel: vscode.WebviewPanel;
    private readonly _extensionUri: vscode.Uri;
    private _disposables: vscode.Disposable[] = [];
    private _debugSession: vscode.DebugSession | undefined;
    private _treeRoots: Map<number, TreeNode> = new Map(); // root CID -> tree node
    /** Cache of the last snapshot, used by selectNode to find frame indices. */
    private _lastSnapshot: SnapshotData | undefined;

    private constructor(panel: vscode.WebviewPanel, extensionUri: vscode.Uri) {
        this._panel = panel;
        this._extensionUri = extensionUri;

        // Set the webview's initial html content
        this._update();

        // Listen for when the panel is disposed
        this._panel.onDidDispose(() => this.dispose(), null, this._disposables);

        // Handle messages from the webview
        this._panel.webview.onDidReceiveMessage(
            async (message) => {
                switch (message.command) {
                    case 'reset':
                        await this.handleReset();
                        break;
                    case 'genWhitelist':
                        await this.handleGenWhitelist();
                        break;
                    case 'exportSession':
                        // [ardb-export-button] 面板按钮入口，与命令面板的
                        // ARD: Export Session 走同一套导出逻辑
                        await vscode.commands.executeCommand('ardb.exportSession');
                        break;
                    case 'trace':
                        await this.handleTrace(message.symbol);
                        break;
                    case 'snapshot':
                        await this.handleSnapshot();
                        break;
                    case 'selectNode':
                        await this.handleSelectNode(message);
                        break;
                    case 'locate':
                        await this.handleLocate(message.symbol);
                        break;
                    case 'refreshCandidates':
                        await this.handleRefreshCandidates();
                        break;
                    case 'updateWhitelistCrates':
                        // [ardb-apply-cardinality]
                        await this.handleUpdateWhitelistCrates(
                            message.enabledCrates, message.functionSymbols);
                        break;
                }
            },
            null,
            this._disposables
        );

        // Listen for debug session changes
        vscode.debug.onDidChangeActiveDebugSession((session) => {
            this._debugSession = session?.type === 'ardb' ? session : undefined;
        }, null, this._disposables);
    }

    public static createOrShow(extensionUri: vscode.Uri): AsyncInspectorPanel {
        const column = vscode.window.activeTextEditor
            ? vscode.window.activeTextEditor.viewColumn
            : undefined;

        // If we already have a panel, show it
        if (AsyncInspectorPanel.currentPanel) {
            AsyncInspectorPanel.currentPanel._panel.reveal(column);
            return AsyncInspectorPanel.currentPanel;
        }

        // Otherwise, create a new panel
        const panel = vscode.window.createWebviewPanel(
            'asyncInspector',
            'Async Inspector',
            column || vscode.ViewColumn.Two,
            {
                enableScripts: true,
                localResourceRoots: [extensionUri],
                retainContextWhenHidden: true
            }
        );

        AsyncInspectorPanel.currentPanel = new AsyncInspectorPanel(panel, extensionUri);
        return AsyncInspectorPanel.currentPanel;
    }

    public reveal(): void {
        this._panel.reveal();
    }

    /**
     * Called when the debug adapter sends a "stopped" event.
     * Triggers snapshot refresh automatically when the inferior has been
     * started (not the synthetic "entry" stop).
     */
    public onDebugStopped(session: vscode.DebugSession, stoppedBody: any): void {
        this._debugSession = session;
        const isEntry = stoppedBody?.reason === 'entry';
        console.log(`[AsyncInspector] onDebugStopped reason=${stoppedBody?.reason} isEntry=${isEntry} hasSession=${!!this._debugSession}`);

        if (!isEntry) {
            // Refresh snapshot on breakpoint stop
            this.handleSnapshot().catch((e) => {
                console.error('[AsyncInspector] onDebugStopped handlers failed:', e);
            });
        }
    }

    private async handleReset(): Promise<void> {
        if (this._debugSession) {
            await this._debugSession.customRequest('ardb-reset');
            this._treeRoots.clear();
            this._update();
            vscode.window.showInformationMessage('ARD reset completed');
        }
    }

    private async handleGenWhitelist(): Promise<void> {
        if (this._debugSession) {
            const result = await this._debugSession.customRequest('ardb-gen-whitelist');
            const grouped = result?.groupedWhitelist;
            if (grouped) {
                this._panel.webview.postMessage({
                    command: 'updateGroupedWhitelist',
                    groupedWhitelist: grouped
                });
            }
        }
    }

    private async handleTrace(symbol: string): Promise<void> {
        if (this._debugSession) {
            await this._debugSession.customRequest('ardb-trace', { symbol });
            vscode.window.showInformationMessage(`Tracing: ${symbol}`);
        }
    }

    // [ardb-refresh-snapshot-method] Public entry so the command palette can ask
    // the panel to re-pull a snapshot (the toolbar button was removed in v2).
    public async refreshSnapshot(): Promise<void> {
        await this.handleSnapshot();
    }

    private async handleSnapshot(): Promise<void> {
        if (!this._debugSession) {
            console.warn('[AsyncInspector] handleSnapshot: no debug session');
            return;
        }

        const result = await this._debugSession.customRequest('ardb-get-snapshot');
        const snapshot = result?.snapshot as SnapshotData | undefined;
        console.log('[AsyncInspector] handleSnapshot: result =', snapshot ? `thread_id=${snapshot.thread_id}, path.length=${snapshot.path.length}` : 'null');
        if (snapshot) {
            this._lastSnapshot = snapshot;
            this.updateTreeFromSnapshot(snapshot);
            // [ardb-ended-render] 已结束的协程单独成为进程组下的根节点。
            // 内核异步函数生命周期极短，停住时已退出影子栈，只能靠这份列表显示。
            this.mergeEndedCorosIntoTree(snapshot);

            this._panel.webview.postMessage({
                command: 'updateTree',
                treeData: Array.from(this._treeRoots.values()),
            });
        }
    }

    private async handleSelectNode(message: any): Promise<void> {
        if (!this._debugSession) {
            return;
        }

        // 1. 树节点在快照合并时已持久化源码位置 —— 直接跳转。
        //    对 async/sync 节点都成立，且不依赖"该节点是否还在最近一次
        //    快照路径里"（旧节点同样可跳）。
        const file = message?.fullname || message?.file;
        const line = message?.line || 0;
        if (file && line > 0) {
            await this.handleSelectFrame(file, line);
            return;
        }

        const cid = message?.cid;
        if (cid !== null && cid !== undefined) {
            // 2. 旧数据回退：按 CID 在最近一次快照路径里找源码位置。
            const snapshot = this._lastSnapshot;
            if (snapshot) {
                for (let i = 0; i < snapshot.path.length; i++) {
                    const node = snapshot.path[i];
                    if (node.type === 'async' && node.cid === cid) {
                        const filePath = node.fullname || node.file;
                        const nodeLine = node.line || 0;
                        if (filePath && nodeLine > 0) {
                            await this.handleSelectFrame(filePath, nodeLine);
                            return;
                        }
                        break;
                    }
                }
            }
        }

        // 3. 同步节点没有源码位置时：用节点记录的 PC 问 GDB。
        const addr = message?.addr;
        if (addr) {
            try {
                const result = await this._debugSession.customRequest('ardb-execute-command', {
                    command: `info line *${addr}`
                });
                const output = result?.result || '';
                const match = output.match(/Line\s+(\d+)\s+of\s+"([^"]+)"/);
                if (match) {
                    await this.handleSelectFrame(match[2], parseInt(match[1], 10));
                    return;
                }
            } catch (error) {
                console.error('Failed to locate node address:', error);
            }
        }

        vscode.window.showWarningMessage('No source info available for this node');
    }

    private async handleLocate(symbol: string): Promise<void> {
        if (!this._debugSession) {
            vscode.window.showWarningMessage('No active debug session');
            return;
        }

        try {
            const result = await this._debugSession.customRequest('ardb-execute-command', {
                command: `info line '${symbol}'`
            });
            const output = result?.result || '';
            const match = output.match(/Line\s+(\d+)\s+of\s+"([^"]+)"/);
            if (match) {
                const line = parseInt(match[1], 10);
                const filePath = match[2];
                await this.handleSelectFrame(filePath, line);
            } else {
                vscode.window.showWarningMessage(`Cannot locate source for: ${symbol}`);
            }
        } catch (error) {
            console.error('Failed to locate symbol:', error);
            vscode.window.showWarningMessage(`Failed to locate: ${symbol}`);
        }
    }

    private async handleRefreshCandidates(): Promise<void> {
        if (this._debugSession) {
            // Try grouped whitelist first
            const result = await this._debugSession.customRequest('ardb-get-whitelist-grouped');
            const grouped = result?.groupedWhitelist;
            if (grouped) {
                this._panel.webview.postMessage({
                    command: 'updateGroupedWhitelist',
                    groupedWhitelist: grouped
                });
            } else {
                // Fallback to flat candidate list
                const candResult = await this._debugSession.customRequest('ardb-get-whitelist-candidates');
                const candidates = candResult?.candidates || [];
                this._panel.webview.postMessage({
                    command: 'updateCandidates',
                    candidates: candidates
                });
            }
        }
    }

    private async handleUpdateWhitelistCrates(
        enabledCrates: string[],
        functionSymbols?: string[],
    ): Promise<void> {
        if (this._debugSession) {
            // [ardb-apply-cardinality] functionSymbols 是用户逐个 Trace 的函数，
            // 让 Python 侧在写完 crate 白名单后补装它们。
            const resp: any = await this._debugSession.customRequest('ardb-update-whitelist', {
                enabledCrates,
                functionSymbols: functionSymbols ?? [],
            });
            const n = resp?.functionTraced ?? 0;
            vscode.window.showInformationMessage(
                `Whitelist updated: ${enabledCrates.length} crate(s)` +
                (n ? `, ${n} function(s)` : ''));
        }
    }

    /**
     * Handle frame selection from the webview.
     * Opens the source file at the given line in VS Code editor.
     */
    private async handleSelectFrame(file: string, line: number): Promise<void> {
        if (!file) {
            return;
        }

        try {
            let uri: vscode.Uri;
            if (file.startsWith('/')) {
                uri = vscode.Uri.file(file);
            } else {
                const workspaceFolder = vscode.workspace.workspaceFolders?.[0]?.uri;
                if (workspaceFolder) {
                    uri = vscode.Uri.joinPath(workspaceFolder, file);
                } else {
                    uri = vscode.Uri.file(file);
                }
            }
            const doc = await vscode.workspace.openTextDocument(uri);
            const targetLine = Math.max(0, line - 1);
            await vscode.window.showTextDocument(doc, {
                selection: new vscode.Range(targetLine, 0, targetLine, 0),
                preserveFocus: false,
                viewColumn: vscode.ViewColumn.One,
            });
        } catch (error) {
            console.error('Failed to open source file:', error);
            vscode.window.showWarningMessage(`Cannot open file: ${file}`);
        }
    }

    private updateTreeFromSnapshot(snapshot: SnapshotData): void {
        if (snapshot.path.length === 0) {
            return;
        }

        // Prefer the first coroutine node (cid != null) as the tree root.
        // The physical-stack fallback (sync code / before the first poll) may
        // produce a path where NO node has a cid (env ptr unreadable) — in
        // that case fall back to the first node so the chain still renders.
        let rootIndex = -1;
        for (let i = 0; i < snapshot.path.length; i++) {
            if (snapshot.path[i].cid !== null) {
                rootIndex = i;
                break;
            }
        }

        if (rootIndex < 0) {
            rootIndex = 0;
        }

        const rootNode = snapshot.path[rootIndex];
        if (!rootNode) {
            return;
        }

        // Coroutine roots are keyed by cid; a physical-stack fallback chain
        // (root cid === null) is transient — replace it on every stop instead
        // of merging chains from different stop locations.
        const rootKey = rootNode.cid ?? -1;
        if (rootNode.cid === null) {
            this._treeRoots.delete(-1);
        }

        let root = this._treeRoots.get(rootKey);
        if (!root) {
            root = {
                type: rootNode.type,
                cid: rootNode.cid,
                task_ptr: (rootNode as any).task_ptr,
                func: rootNode.func,
                addr: rootNode.addr,
                poll: rootNode.poll,
                state: rootNode.state,
                space: (rootNode as any).space,
                file: rootNode.file,
                fullname: rootNode.fullname,
                line: rootNode.line,
                // [ardb-proc-group]
                pid: (rootNode as any).pid,
                thread_id: (rootNode as any).thread_id,
                process_name: (rootNode as any).process_name,
                children: []
            };
            this._treeRoots.set(rootKey, root);
        } else {
            root.type = rootNode.type;
            root.poll = rootNode.poll;
            root.state = rootNode.state;
            root.space = (rootNode as any).space;
            // [ardb-proc-group]
            root.pid = (rootNode as any).pid;
            root.thread_id = (rootNode as any).thread_id;
            root.process_name = (rootNode as any).process_name;
        }

        this.mergePathIntoTree(root, snapshot.path, rootIndex + 1);
    }

    /**
     * [ardb-ended-render-2] 把 snapshot.ended_coros 里的协程并入树。
     *
     * 这些协程曾经被 poll 过，但停下时已经退出影子栈，不在 snapshot.path 上。
     * 它们无法挂回原来的父链（父子关系已断），因此收进该 pid 的根节点列表：
     * pid 已有根就复用第一个，没有就新建一个占位根承载。
     *
     * _treeRoots 的键是 root CID。占位根用负数键，避开真实 CID（恒为正）。
     */
    private mergeEndedCorosIntoTree(snapshot: SnapshotData): void {
        const ended = (snapshot as any).ended_coros as Array<any> | undefined;
        if (!Array.isArray(ended) || ended.length === 0) {
            return;
        }
        // [ardb-ended-render-5] 判定依据只有一个：后端 ended_coros 是否含该 cid。
        // 后端用影子栈（stack）判断"是否已结束"，而 snapshot.path 来自另一条
        // 采集路径，两者可能不一致；不能拿 path 当"还活着"的证据。
        const activeNodesByCid = new Map<number, TreeNode>();
        const collectActive = (n: TreeNode) => {
            if (n.cid !== null && n.cid !== undefined) {
                activeNodesByCid.set(n.cid as number, n);
            }
            for (const c of n.children) collectActive(c);
        };
        for (const r of this._treeRoots.values()) collectActive(r);
        // 每个 pid 挑一个承载根：优先已存在的同 pid 根，否则建占位根
        // [ardb-placeholder-skip] 占位根只是承载已结束协程的容器，不能反过来
        // 被当作该进程的活跃根（否则它会以「SYNC pipetest / Addr: 空」的形式
        // 出现在树里）。建表时按 _placeholder 标记跳过。
        const carrierByPid = new Map<number, TreeNode>();
        for (const root of this._treeRoots.values()) {
            if ((root as any)._placeholder === true) {
                continue;
            }
            const rpid = (root as any).pid;
            if (rpid !== undefined && rpid !== null && !carrierByPid.has(rpid)) {
                carrierByPid.set(rpid, root);
            }
        }
        for (const rec of ended) {
            const cid = rec?.cid;
            if (cid === null || cid === undefined) {
                continue;
            }
            // 已在活跃树里：只打 ended 标记，不重复插入
            const existingNode = activeNodesByCid.get(cid);
            if (existingNode !== undefined) {
                (existingNode as any).ended = true;
                continue;
            }
            const pid = (rec.pid !== undefined && rec.pid !== null) ? rec.pid : 0;
            // [ardb-ended-render-3] 显式判空，避免 TS 把 carrier 收窄成 undefined
            let carrier: TreeNode | undefined = carrierByPid.get(pid);
            if (carrier === undefined) {
                // 负数键：真实 root CID 恒为正，不会冲突
                const placeholderKey = -100000 - pid;
                const existing = this._treeRoots.get(placeholderKey);
                if (existing !== undefined) {
                    carrier = existing;
                } else {
                    const created: TreeNode = {
                        type: 'sync',
                        cid: null,
                        _placeholder: true,
                        func: (rec.process_name || (pid === 0 ? 'kernel' : `进程 #${pid}`)),
                        addr: '',
                        poll: 0,
                        state: 0,
                        space: rec.space || 'kernel',
                        file: '',
                        fullname: '',
                        line: 0,
                        pid,
                        process_name: rec.process_name || '',
                        thread_id: rec.thread_id,
                        children: [],
                    };
                    this._treeRoots.set(placeholderKey, created);
                    carrier = created;
                }
                carrierByPid.set(pid, carrier);
            }
            const host: TreeNode = carrier;
            if (host.children.some(c => c.cid === cid)) {
                continue;
            }
            host.children.push({
                type: rec.type || 'async',
                cid,
                task_ptr: rec.task_ptr,
                func: rec.func || '',
                addr: rec.addr || '',
                poll: rec.poll ?? 0,
                state: rec.state ?? 0,
                space: rec.space || 'kernel',
                ended: true,
                file: rec.file || '',
                fullname: rec.fullname || '',
                line: rec.line ?? 0,
                pid,
                process_name: rec.process_name || '',
                thread_id: rec.thread_id,
                children: [],
            } as any);
        }
    }

    private mergePathIntoTree(
        parent: TreeNode,
        path: Array<SnapshotData['path'][0]>,
        startIndex: number,
    ): void {
        let current = parent;

        for (let i = startIndex; i < path.length; i++) {
            const node = path[i];

            if (node.cid !== null) {
                let child = current.children.find(c => c.cid === node.cid);
                if (!child) {
                    child = {
                        type: node.type,
                        cid: node.cid,
                        task_ptr: (node as any).task_ptr,
                        func: node.func,
                        addr: node.addr,
                        poll: node.poll,
                        state: node.state,
                        space: (node as any).space,
                            ended: (node as any).ended === true, // [ardb-seen-coros-3]
                        file: node.file,
                        fullname: node.fullname,
                        line: node.line,
                        // [ardb-proc-group]
                        pid: (node as any).pid,
                        thread_id: (node as any).thread_id,
                        process_name: (node as any).process_name,
                        children: [],
                    };
                    current.children.push(child);
                } else {
                    child.type = node.type;
                    child.poll = node.poll;
                    child.state = node.state;
                    child.space = (node as any).space;
                    // [ardb-proc-group]
                    child.pid = (node as any).pid;
                    child.thread_id = (node as any).thread_id;
                    child.process_name = (node as any).process_name;
                }
                current = child;
            } else {
                let child = current.children.find(
                    c => c.cid === null && c.func === node.func && c.addr === node.addr
                );
                if (!child) {
                    child = {
                        type: node.type,
                        cid: null,
                        task_ptr: (node as any).task_ptr,
                        func: node.func,
                        addr: node.addr,
                        poll: node.poll,
                        state: node.state,
                        space: (node as any).space,
                            ended: (node as any).ended === true, // [ardb-seen-coros-3]
                        file: node.file,
                        fullname: node.fullname,
                        line: node.line,
                        // [ardb-proc-group]
                        pid: (node as any).pid,
                        thread_id: (node as any).thread_id,
                        process_name: (node as any).process_name,
                        children: [],
                    };
                    current.children.push(child);
                }
                current = child;
            }
        }
    }

    private _update(): void {
        const webview = this._panel.webview;
        this._panel.webview.html = this._getHtmlForWebview(webview);
    }

    private _getHtmlForWebview(webview: vscode.Webview): string {
        const scriptPath = vscode.Uri.joinPath(this._extensionUri, 'src', 'webview', 'asyncInspector.js');
        const stylePath = vscode.Uri.joinPath(this._extensionUri, 'src', 'webview', 'asyncInspector.css');

        const scriptUri = webview.asWebviewUri(scriptPath);
        const styleUri = webview.asWebviewUri(stylePath);

        return `<!DOCTYPE html>
            <html lang="en">
            <head>
                <meta charset="UTF-8">
                <meta name="viewport" content="width=device-width, initial-scale=1.0">
                <link href="${styleUri}" rel="stylesheet">
                <title>Async Inspector</title>
            </head>
            <body>
                <div class="container">
                    <div class="toolbar">
                        <button id="resetBtn" class="btn">Reset</button>
                        <button id="genWhitelistBtn" class="btn">Gen Whitelist</button>
                        <button id="exportBtn" class="btn" title="Export the logical call chains of this session as JSON for AI consumption">Export JSON</button>
                    </div>
                    <div class="main-content">
                        <div class="tree-panel">
                            <h3>Logical Call Tree</h3>
                            <div id="treeContainer"></div>
                        </div>
                        <div class="side-panel">
                            <div class="trace-root-section">
                                <h3>Trace Root</h3>
                                <div id="traceRootDisplay" class="trace-root-display">Optional. Coroutines are traced automatically; setting a root only narrows the view.</div>
                            </div>
                            <div class="whitelist-section">
                                <h3>Whitelist</h3>
                                <div id="whitelistContainer"></div>
                            </div>
                        </div>
                    </div>
                </div>
                <script>
                    window.treeData = ${JSON.stringify(Array.from(this._treeRoots.values()))};
                </script>
                <script src="${scriptUri}"></script>
            </body>
            </html>`;
    }

    public dispose(): void {
        AsyncInspectorPanel.currentPanel = undefined;
        this._panel.dispose();
        while (this._disposables.length) {
            const x = this._disposables.pop();
            if (x) {
                x.dispose();
            }
        }
    }
}

interface TreeNode {
    type: 'async' | 'sync';
    cid: number | null;
    // [ardb-task-ptr-frontend] 方案 §7.3：task 指针是协程的一等身份，cid 退为辅助
    task_ptr?: string;
    func: string;
    addr: string;
    poll: number;
    state: number | string;
    space?: 'kernel' | 'user' | 'unknown';
    ended?: boolean; // [ardb-seen-coros-3] 曾经出现过、现已结束
    file?: string;
    fullname?: string;
    line?: number;
    // [ardb-proc-group] 进程归属，用于前端分组
    pid?: number;
    process_name?: string;
    // [ardb-threadid-frontend] 方案 §5.2：只保留当前所在核（快照的 thread_id）
    thread_id?: number;
    // [ardb-placeholder-skip-2] 承载已结束协程的占位根标记；这类节点不是真实协程，
    // 不能被当作进程的活跃根，也不应渲染成节点。
    _placeholder?: boolean;
    children: TreeNode[];
}
