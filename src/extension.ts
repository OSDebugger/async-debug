import * as vscode from 'vscode';
import * as path from 'path';
import { ARDDebugAdapterFactory } from './debugAdapter';
import { AsyncInspectorPanel } from './webview/asyncInspectorPanel';
import { AsyncTreeDataProvider } from './webview/asyncSidebarTree';
import { Border } from './breakpointGroups';

let inspectorPanel: AsyncInspectorPanel | undefined;
let sidebarTreeProvider: AsyncTreeDataProvider | undefined; // [ardb-sidebar-tree]
let whitelistWatcher: vscode.FileSystemWatcher | undefined;

// Substitute common VS Code variables in a string from launch.json.
// VS Code does not substitute variables when you read launch.json via the API.
function variablesSubstitution(str: string): string {
    const workspaceFolders = vscode.workspace.workspaceFolders;
    const workspace = workspaceFolders?.length ? workspaceFolders[0] : undefined;
    str = str.replace(/\${workspaceFolder}/g, workspace?.uri.fsPath ?? '');
    str = str.replace(/\${workspaceFolderBasename}/g, workspace?.name ?? '');
    str = str.replace(/\${userHome}/g, process.env.HOME ?? process.env.USERPROFILE ?? '');
    str = str.replace(/\${env:(.*?)}/g, (_, key) => process.env[key] ?? '');
    return str;
}

export function activate(context: vscode.ExtensionContext) {
    console.log('ARD Debug Adapter extension is now active');

    // Create and register debug adapter factory
    const debugAdapterFactory = new ARDDebugAdapterFactory(context);
    const disposable = vscode.debug.registerDebugAdapterDescriptorFactory('ardb', debugAdapterFactory);
    context.subscriptions.push(disposable, debugAdapterFactory);

    // Register DebugAdapterTracker EARLY — before any session starts —
    // so that stopped events from the very first session are captured.

    // [ardb-sidebar-tree] 侧边栏精简视图（方案 §6）。
    // 用 TreeDataProvider 而非 WebviewViewProvider：后者在本环境注册成功
    // 但 resolveWebviewView 从不被调用，视图始终提示“没有可提供视图数据”。
    sidebarTreeProvider = new AsyncTreeDataProvider();
    try {
        const treeReg = vscode.window.registerTreeDataProvider(
            AsyncTreeDataProvider.viewType, sidebarTreeProvider);
        context.subscriptions.push(treeReg);
    } catch (e: any) {
        // 注册失败不影响其余功能，仅忽略
        console.error('[ardb] registerTreeDataProvider failed:', e);
    }
    const trackerDisposable = vscode.debug.registerDebugAdapterTrackerFactory('ardb', {
        createDebugAdapterTracker: (_session: vscode.DebugSession) => {
            return {
                onDidSendMessage: (message: any) => {
                    if (message.type === 'event' && message.event === 'stopped') {
                        if (inspectorPanel) {
                            inspectorPanel.onDebugStopped(_session, message.body);
                        }
                        // [ardb-sidebar-tree] 稍等快照落盘后刷新侧边栏
                        setTimeout(() => {
                            const ws = vscode.workspace.workspaceFolders?.[0]?.uri.fsPath;
                            if (ws && sidebarTreeProvider) {
                                sidebarTreeProvider.update(path.join(ws, 'temp', 'ardb_snapshot.json'));
                            }
                        }, 800);
                    }
                    if (message.type === 'event' && message.event === 'showInformationMessage') {
                        vscode.window.showInformationMessage(message.body);
                    }
                    if (message.type === 'event' && message.event === 'showErrorMessage') {
                        vscode.window.showErrorMessage(message.body);
                    }
                }
            };
        }
    });
    context.subscriptions.push(trackerDisposable);


    // Register command to open async inspector
    const openInspectorCommand = vscode.commands.registerCommand('ardb.openInspector', () => {
        if (!inspectorPanel) {
            inspectorPanel = AsyncInspectorPanel.createOrShow(context.extensionUri);
        } else {
            inspectorPanel.reveal();
        }
    });

    // Register command to trace function from editor
    // [ardb-refresh-snapshot-cmd] Manual escape hatch for snapshots. The toolbar
    // button was removed because snapshots refresh automatically on every stop;
    // this stays for the stops that are consumed silently (border single-stepping).
    const refreshSnapshotCommand = vscode.commands.registerCommand('ardb.refreshSnapshot', async () => {
        if (!inspectorPanel) {
            inspectorPanel = AsyncInspectorPanel.createOrShow(context.extensionUri);
        } else {
            inspectorPanel.reveal();
        }
        await inspectorPanel.refreshSnapshot();
    });

    // [ardb-export-cmd] 把当前调试会话的全部快照导出为 AI 可读的 JSON
    const exportSessionCommand = vscode.commands.registerCommand('ardb.exportSession', async () => {
        const debugSession = vscode.debug.activeDebugSession;
        if (!debugSession || debugSession.type !== 'ardb') {
            vscode.window.showWarningMessage('No active ARD debug session');
            return;
        }
        // [ardb-export-fix3] 默认路径放到工作区的 temp/ 下（原来 Uri.file('...')
        // 会被解析成根目录 /ardb_session.json，没有写权限）
        const ws = vscode.workspace.workspaceFolders?.[0]?.uri;
        const defaultUri = ws
            ? vscode.Uri.joinPath(ws, 'temp', 'ardb_session.json')
            : vscode.Uri.file('ardb_session.json');
        const target = await vscode.window.showSaveDialog({
            filters: { 'JSON': ['json'] },
            saveLabel: 'Export Session',
            defaultUri,
        });
        if (!target) {
            return;
        }
        try {
            const resp: any = await debugSession.customRequest('ardbExportSession', {
                path: target.fsPath,
            });
            if (resp?.ok) {
                // [ardb-clipboard] 导出成功后把内容放进剪贴板。
                // 面板与 AI 助手之间没有直连通道，最稳的桥是剪贴板：
                // 用户切到 Chat 里 Ctrl+V 就能把整条链路贴进去，
                // 不需要先去文件树里找那个 JSON。
                // 大文件塞进剪贴板会让 Chat 输入框卡顿，所以设上限，
                // 超限时仍保留文件，只提示用户引用文件。
                let copied = false;
                try {
                    const raw = await vscode.workspace.fs.readFile(target);
                    const text = Buffer.from(raw).toString('utf8');
                    if (text.length <= 512 * 1024) {
                        await vscode.env.clipboard.writeText(text);
                        copied = true;
                    }
                } catch {
                    // 复制失败不影响导出结果，忽略
                }
                const msg = copied
                    ? `Session exported: ${target.fsPath} (${resp.snapshots ?? 0} snapshots) — copied to clipboard, paste into Chat`
                    : `Session exported: ${target.fsPath} (${resp.snapshots ?? 0} snapshots)`;
                const open = await vscode.window.showInformationMessage(
                    msg, 'Open', 'Reveal');
                if (open === 'Open') {
                    await vscode.window.showTextDocument(target);
                } else if (open === 'Reveal') {
                    await vscode.commands.executeCommand('revealFileInOS', target);
                }
            } else {
                vscode.window.showErrorMessage(`Export failed: ${resp?.error ?? 'unknown'}`);
            }
        } catch (e: any) {
            vscode.window.showErrorMessage(`Export failed: ${e?.message ?? e}`);
        }
    });

    const traceFunctionCommand = vscode.commands.registerCommand('ardb.traceFunction', async () => {
        const editor = vscode.window.activeTextEditor;
        if (!editor) {
            vscode.window.showWarningMessage('No active editor');
            return;
        }

        const selection = editor.selection;
        const document = editor.document;
        const wordRange = document.getWordRangeAtPosition(selection.active);
        if (!wordRange) {
            vscode.window.showWarningMessage('No symbol at cursor');
            return;
        }

        const symbol = document.getText(wordRange);
        const debugSession = vscode.debug.activeDebugSession;
        if (!debugSession || debugSession.type !== 'ardb') {
            vscode.window.showWarningMessage('No active ARD debug session');
            return;
        }

        try {
            await debugSession.customRequest('ardb-trace', { symbol });
            vscode.window.showInformationMessage(`Tracing function: ${symbol}`);
        } catch (error) {
            vscode.window.showErrorMessage(`Failed to trace function: ${error}`);
        }
    });

    // -----------------------------------------------------------------------
    // OS debug commands
    // -----------------------------------------------------------------------

    // Read border_breakpoints from launch.json and set them in the debug session
    const setBorderBreakpointsCmd = vscode.commands.registerCommand(
        'ardb.setBorderBreakpointsFromLaunchJSON',
        () => {
            const config = vscode.workspace.getConfiguration('launch', vscode.workspace.workspaceFolders?.[0].uri);
            const configurations: any[] = config.get('configurations') ?? [];
            const borders: Array<{ filepath?: string; line?: number; function?: string }> = configurations[0]?.border_breakpoints ?? [];
            for (const b of borders) {
                const border = new Border(b.filepath, b.line, b.function);
                // Only set a VS Code SourceBreakpoint when filepath + line are provided
                if (border.filepath && border.line !== undefined) {
                    const bp = new vscode.SourceBreakpoint(
                        new vscode.Location(vscode.Uri.file(border.filepath), new vscode.Position(border.line - 1, 0)),
                        true
                    );
                    vscode.debug.addBreakpoints([bp]);
                }
                vscode.debug.activeDebugSession?.customRequest('setBorder', border);
            }
            vscode.window.showInformationMessage('Border breakpoints from launch.json set.');
        }
    );

    // Read hook_breakpoints from launch.json and set them in the debug session
    const setHookBreakpointsCmd = vscode.commands.registerCommand(
        'ardb.setHookBreakpointsFromLaunchJSON',
        () => {
            const config = vscode.workspace.getConfiguration('launch', vscode.workspace.workspaceFolders?.[0].uri);
            const configurations: any[] = config.get('configurations') ?? [];
            const hooks: any[] = configurations[0]?.hook_breakpoints ?? [];
            for (const h of hooks) {
                const hook = {
                    breakpoint: {
                        file: h.breakpoint.file ? variablesSubstitution(h.breakpoint.file) : undefined,
                        line: h.breakpoint.line,
                        function: h.breakpoint.function,
                    },
                    behavior: {
                        functionArguments: h.behavior.functionArguments ? variablesSubstitution(h.behavior.functionArguments) : '',
                        functionBody: h.behavior.functionBody ? variablesSubstitution(h.behavior.functionBody) : '',
                        isAsync: h.behavior.isAsync ?? false,
                    },
                };
                // Only set a VS Code SourceBreakpoint when file + line are available
                if (hook.breakpoint.file && hook.breakpoint.line !== undefined) {
                    const bp = new vscode.SourceBreakpoint(
                        new vscode.Location(vscode.Uri.file(hook.breakpoint.file), new vscode.Position(hook.breakpoint.line - 1, 0)),
                        true
                    );
                    vscode.debug.addBreakpoints([bp]);
                }
                vscode.debug.activeDebugSession?.customRequest('setHookBreakpoint', hook);
            }
            vscode.window.showInformationMessage('Hook breakpoints from launch.json set.');
        }
    );

    // Right-click a breakpoint in the editor gutter → set it as a border
    const setBreakpointAsBorderCmd = vscode.commands.registerCommand(
        'ardb.setBreakpointAsBorder',
        (...args: any[]) => {
            const fullpath: string = args[0]?.uri?.fsPath;
            const lineNumber: number = args[0]?.lineNumber;
            if (!fullpath || !lineNumber) return;
            vscode.debug.activeDebugSession?.customRequest('setBorder', new Border(fullpath, lineNumber));
        }
    );

    // Disable a border (breakpoint stays, just no longer acts as a border)
    const disableBorderCmd = vscode.commands.registerCommand(
        'ardb.disableBorderOfThisBreakpointGroup',
        (...args: any[]) => {
            const fullpath: string = args[0]?.uri?.fsPath;
            const lineNumber: number = args[0]?.lineNumber;
            if (!fullpath || !lineNumber) return;
            vscode.debug.activeDebugSession?.customRequest('disableBorder', new Border(fullpath, lineNumber));
        }
    );

    // Remove all breakpoints from both VS Code UI and GDB
    const removeAllBreakpointsCmd = vscode.commands.registerCommand(
        'ardb.removeAllCliBreakpoints',
        () => {
            vscode.commands.executeCommand('workbench.debug.viewlet.action.removeAllBreakpoints');
            vscode.debug.activeDebugSession?.customRequest('removeAllCliBreakpoints');
            vscode.window.showInformationMessage('All breakpoints removed.');
        }
    );

    context.subscriptions.push(
        openInspectorCommand,
        refreshSnapshotCommand,
        exportSessionCommand,
        traceFunctionCommand,
        setBorderBreakpointsCmd,
        setHookBreakpointsCmd,
        setBreakpointAsBorderCmd,
        disableBorderCmd,
        removeAllBreakpointsCmd,
    );

    // Open inspector automatically when debug session starts + setup whitelist watcher
    const onDidStartDebugSession = vscode.debug.onDidStartDebugSession((session) => {
        if (session.type === 'ardb') {
            if (!inspectorPanel) {
                inspectorPanel = AsyncInspectorPanel.createOrShow(context.extensionUri);
            }

            // Setup whitelist file watcher
            const workspaceFolder = session.workspaceFolder?.uri.fsPath;
            if (workspaceFolder) {
                const whitelistPath = path.join(workspaceFolder, 'temp', 'poll_functions.txt');
                whitelistWatcher = vscode.workspace.createFileSystemWatcher(
                    new vscode.RelativePattern(
                        path.dirname(whitelistPath),
                        path.basename(whitelistPath),
                    ),
                );
                whitelistWatcher.onDidChange(async () => {
                    try {
                        await session.customRequest('ardb-execute-command', {
                            command: 'ardb-load-whitelist',
                        });
                    } catch (error) {
                        console.error('Failed to reload whitelist:', error);
                    }
                });
            }
        }
    });

    context.subscriptions.push(onDidStartDebugSession);

    // Clean up when debug session ends
    const onDidTerminateDebugSession = vscode.debug.onDidTerminateDebugSession((session) => {
        if (session.type === 'ardb') {
            if (whitelistWatcher) {
                whitelistWatcher.dispose();
                whitelistWatcher = undefined;
            }
            if (inspectorPanel) {
                inspectorPanel.dispose();
                inspectorPanel = undefined;
            }
        }
    });

    context.subscriptions.push(onDidTerminateDebugSession);
}

export function deactivate() {
    if (whitelistWatcher) {
        whitelistWatcher.dispose();
        whitelistWatcher = undefined;
    }
    if (inspectorPanel) {
        inspectorPanel.dispose();
        inspectorPanel = undefined;
    }
}
