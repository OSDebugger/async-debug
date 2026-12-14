// [ardb-ui-v2] front-end changes applied
(function() {
    const vscode = acquireVsCodeApi();
    let treeData = window.treeData || [];
    let selectedNode = null;

    // Grouped whitelist state
    let groupedWhitelist = null;
    let enabledCrates = new Set();

    // Trace root state (仅展示当前已 trace 的函数)
    let traceRoots = [];

    // [ardb-sync-collapse] 被用户展开的同步帧折叠块（key → true）
    const expandedCollapse = new Set();

    // Flat candidates fallback
    let candidates = [];

    // Initialize UI
    function init() {
        renderTree(treeData);
        setupEventListeners();
        requestCandidates();
    }

    function setupEventListeners() {
        document.getElementById('resetBtn').addEventListener('click', () => {
            traceRoots = [];
            groupedWhitelist = null;
            enabledCrates = new Set();
            candidates = [];
            renderTraceRootSection();
            renderGroupedWhitelist(null);
            vscode.postMessage({ command: 'reset' });
        });

        document.getElementById('genWhitelistBtn').addEventListener('click', () => {
            vscode.postMessage({ command: 'genWhitelist' });
        });

        // [ardb-export-button-js] 导出本次会话的逻辑执行流为 JSON
        const exportBtn = document.getElementById('exportBtn');
        if (exportBtn) {
            exportBtn.addEventListener('click', () => {
                vscode.postMessage({ command: 'exportSession' });
            });
        }

        // [ardb-ui-v2] Snapshot button removed: snapshots refresh automatically on
        // every debug stop. Manual refresh stays available via the command palette
        // ("ARD: Refresh Snapshot").
    }

    // -----------------------------------------------------------------------
    // Tree rendering
    // -----------------------------------------------------------------------

    function renderTree(roots) {
        const container = document.getElementById('treeContainer');
        container.innerHTML = '';

        if (roots.length === 0) {
            container.innerHTML = '<div class="placeholder-text">No call tree available. Start debugging and set a trace point.</div>';
            return;
        }

        // [ardb-proc-group] 按进程分组渲染。
        // 根节点各自带 pid；同一 pid 下的根节点归到同一个进程组。
        // pid 缺失时（后端未提供/物理栈回退）归入 pid=0 组，显示为 "kernel"。
        const groups = new Map();
        roots.forEach(root => {
            const pid = (root.pid !== undefined && root.pid !== null) ? root.pid : 0;
            if (!groups.has(pid)) {
                groups.set(pid, {
                    pid,
                    name: root.process_name || '',
                    roots: [],
                });
            }
            groups.get(pid).roots.push(root);
        });

        const sorted = Array.from(groups.values()).sort((a, b) => {
            // kernel (0) 放最后，其余按 pid 升序
            if (a.pid === 0) return 1;
            if (b.pid === 0) return -1;
            return a.pid - b.pid;
        });

        sorted.forEach(g => {
            container.appendChild(createProcessGroup(g));
        });
    }

    /**
     * [ardb-proc-group] 一个进程的标题行 + 其下所有树的容器。
     * 进程名优先；没有名字时显示 "进程 #pid"；pid=0 固定显示 kernel。
     */
    function createProcessGroup(group) {
        const wrapper = document.createElement('div');
        wrapper.className = 'proc-group';

        // ---- header ----
        const header = document.createElement('div');
        header.className = 'proc-header';

        const caret = document.createElement('span');
        caret.className = 'proc-caret';
        caret.textContent = '\u25be';   // ▾

        const label = document.createElement('span');
        label.className = 'proc-label';
        const name = group.pid === 0
            ? 'kernel'
            : (group.name || `\u8fdb\u7a0b #${group.pid}`);
        label.textContent = name;

        const count = document.createElement('span');
        count.className = 'proc-count';
        count.textContent = `${group.roots.length}  \u6761\u94fe`;

        header.appendChild(caret);
        header.appendChild(label);
        header.appendChild(count);
        wrapper.appendChild(header);

        // ---- body ----
        const body = document.createElement('div');
        body.className = 'proc-body';
        group.roots.forEach(root => {
            body.appendChild(createTreeNode(root, 0));
        });
        wrapper.appendChild(body);

        // 折叠/展开
        header.addEventListener('click', (e) => {
            e.stopPropagation();
            const collapsed = body.style.display === 'none';
            body.style.display = collapsed ? '' : 'none';
            caret.textContent = collapsed ? '\u25be' : '\u25b8';
        });

        return wrapper;
    }

    function createTreeNode(node, depth) {
        const div = document.createElement('div');
        div.className = `tree-node ${node.type} ${selectedNode === node.cid ? 'selected' : ''}`;
        div.style.marginLeft = `${depth * 20}px`;

        const content = document.createElement('div');
        content.className = 'node-content';

        const typeBadge = document.createElement('span');
        typeBadge.className = 'node-type';
        typeBadge.textContent = node.type === 'async' ? 'ASYNC' : 'SYNC';
        typeBadge.style.color = node.type === 'async' ? '#ff6b6b' : '#51cf66';

        // [ardb-seen-coros-3] 已结束的协程：半透明 + 斜体 + 后缀
        if (node.ended) {
            div.classList.add('node-ended');
        }

        // Kernel / User space badge
        const spaceBadge = document.createElement('span');
        spaceBadge.className = 'node-space';
        const space = node.space || 'unknown';
        if (space === 'kernel') {
            spaceBadge.textContent = 'KERN';
            spaceBadge.style.color = '#f0a040';
        } else if (space === 'user') {
            spaceBadge.textContent = 'USER';
            spaceBadge.style.color = '#40a0f0';
        } else {
            spaceBadge.textContent = '?';
            spaceBadge.style.color = '#888';
        }

        const info = document.createElement('div');
        info.className = 'node-info';

        const func = document.createElement('div');
        func.className = 'node-func';
        func.textContent = node.func;

        const meta = document.createElement('div');
        meta.className = 'node-meta';
        // [ardb-ui-v2] Current core only (never a cross-snapshot collected set:
        // a snapshot only contains the selected thread, so a set would be partial).
        const coreTag = (node.thread_id !== undefined && node.thread_id !== null)
            ? ` | #${node.thread_id}` : '';
        // [ardb-task-ptr-frontend] 方案 §7.3：task 指针是协程的一等身份。
        // 有 task_ptr 时先显示它，cid 退为辅助信息放在后面。
        const taskTag = node.task_ptr ? `Task: ${node.task_ptr}` : '';
        if (node.type === 'async') {
            const parts = [];
            if (taskTag) { parts.push(taskTag); }
            parts.push(`CID: ${node.cid}`);
            parts.push(`Poll: ${node.poll}`);
            parts.push(`State: ${node.state}`);
            meta.textContent = parts.join(' | ') + coreTag;
        } else {
            const parts = [];
            if (taskTag) { parts.push(taskTag); }
            parts.push(`Addr: ${node.addr}`);
            meta.textContent = parts.join(' | ') + coreTag;
        }
        // [ardb-ui-v2] Source location stays as text info; no click-to-jump
        // (for async nodes info-line yields the function's definition line, not
        // the current execution line, so jumping there has little value).
        if (node.file) {
            const fileLine = node.line ? `${node.file}:${node.line}` : node.file;
            const loc = document.createElement('div');
            loc.className = 'node-meta node-loc';
            loc.textContent = fileLine;
            loc.style.opacity = '0.75';
            info.appendChild(loc);
        }

        info.appendChild(func);
        info.appendChild(meta);
        content.appendChild(typeBadge);
        content.appendChild(spaceBadge);
        content.appendChild(info);
        div.appendChild(content);

        // Add click handler
        // [ardb-ui-v2] Selecting a node only highlights it; it no longer triggers a
        // source jump (see the note above about async info-line semantics).
        div.addEventListener('click', (e) => {
            e.stopPropagation();
            selectNode(node.cid);
            vscode.postMessage({
                command: 'selectNode',
                cid: node.cid,
                task_ptr: node.task_ptr,
                func: node.func,
                addr: node.addr,
            });
        });

        // [ardb-sync-collapse] 渲染子节点，连续 sync 段做折叠
        if (node.children && node.children.length > 0) {
            const childrenContainer = document.createElement('div');
            childrenContainer.className = 'node-children';
            renderChildrenCollapsed(childrenContainer, node, depth);
            div.appendChild(childrenContainer);
        }

        return div;
    }

    /**
     * [ardb-sync-collapse] 渲染子节点，把连续的同类型（sync）段收拢。
     *
     * 规则：连续 sync 子节点 > 3 个时，保留首尾各 1 个，
     * 中间折叠为一行摘要，点击展开。异步节点不折叠。
     */
    function renderChildrenCollapsed(container, node, depth) {
        const kids = node.children || [];
        const COLLAPSE_THRESHOLD = 3;
        let i = 0;
        while (i < kids.length) {
            const child = kids[i];
            if (child.type !== 'sync') {
                container.appendChild(createTreeNode(child, depth + 1));
                i++;
                continue;
            }
            // 找连续 sync 段的终点
            let j = i;
            while (j < kids.length && kids[j].type === 'sync') j++;
            const runLen = j - i;
            if (runLen <= COLLAPSE_THRESHOLD) {
                for (let k = i; k < j; k++) {
                    container.appendChild(createTreeNode(kids[k], depth + 1));
                }
                i = j;
                continue;
            }
            // 首
            container.appendChild(createTreeNode(kids[i], depth + 1));
            // 中间
            const hidden = kids.slice(i + 1, j - 1);
            const key = (node.cid ?? -1) + ':' + i + ':' + j;
            if (expandedCollapse.has(key)) {
                hidden.forEach(c => container.appendChild(createTreeNode(c, depth + 1)));
            } else {
                container.appendChild(createCollapseRow(hidden.length, key, depth + 1));
            }
            // 尾
            container.appendChild(createTreeNode(kids[j - 1], depth + 1));
            i = j;
        }
    }

    /**
     * [ardb-sync-collapse] 折叠摘要行：不参与选中高亮，点击展开。
     */
    function createCollapseRow(count, key, depth) {
        const row = document.createElement('div');
        row.className = 'tree-node collapse-row';
        row.style.marginLeft = `${depth * 20}px`;
        const label = document.createElement('span');
        label.className = 'collapse-label';
        label.textContent = `+${count} \u4e2a\u540c\u6b65\u5e27`;
        row.appendChild(label);
        row.addEventListener('click', (e) => {
            e.stopPropagation();
            expandedCollapse.add(key);
            renderTree(treeData);
        });
        return row;
    }

    function selectNode(cid) {
        selectedNode = cid;
        renderTree(treeData);
    }

    function requestCandidates() {
        vscode.postMessage({ command: 'refreshCandidates' });
    }

    // -----------------------------------------------------------------------
    // Trace Root section（仅展示当前已 trace 的根函数列表）
    // -----------------------------------------------------------------------

    function renderTraceRootSection() {
        const display = document.getElementById('traceRootDisplay');
        if (!display) return;

        if (traceRoots.length === 0) {
            display.textContent = 'Optional. Coroutines are traced automatically; setting a root only narrows the view.';
            return;
        }

        display.innerHTML = '';
        traceRoots.forEach(sym => {
            const item = document.createElement('div');
            item.className = 'trace-root-item';
            item.textContent = sym;
            display.appendChild(item);
        });
    }

    /**
     * 当用户在白名单中点击 Trace 按钮时调用
     */
    function addTraceRoot(symbol) {
        if (!traceRoots.includes(symbol)) {
            traceRoots.push(symbol);
        }
        renderTraceRootSection();
    }

    // -----------------------------------------------------------------------
    // Grouped Whitelist rendering
    // -----------------------------------------------------------------------

    function renderGroupedWhitelist(grouped) {
        const container = document.getElementById('whitelistContainer');
        if (!container) return;
        container.innerHTML = '';

        if (!grouped || !grouped.crates || Object.keys(grouped.crates).length === 0) {
            container.innerHTML = '<div class="placeholder-text">No whitelist generated. Click "Gen Whitelist" first.</div>';
            return;
        }

        // Sort: user crates first, then framework crates, alphabetical within each group
        const crateNames = Object.keys(grouped.crates);
        const userCrates = crateNames.filter(c => grouped.crates[c].is_user_crate).sort();
        const frameworkCrates = crateNames.filter(c => !grouped.crates[c].is_user_crate).sort();

        // User crates section
        if (userCrates.length > 0) {
            const header = document.createElement('div');
            header.className = 'section-label';
            header.textContent = 'Your Crates';
            container.appendChild(header);
            userCrates.forEach(name => renderCrateGroup(container, name, grouped.crates[name], false));
        }

        // Framework crates section
        if (frameworkCrates.length > 0) {
            const header = document.createElement('div');
            header.className = 'section-label';
            header.textContent = 'Framework / Library';
            container.appendChild(header);
            frameworkCrates.forEach(name => renderCrateGroup(container, name, grouped.crates[name], false));
        }

        // Apply button
        const applyBtn = document.createElement('button');
        applyBtn.className = 'btn apply-btn';
        applyBtn.textContent = 'Apply Whitelist';
        applyBtn.addEventListener('click', () => {
            // [ardb-apply-cardinality] 同时带上用户逐个 Trace 的函数，
            // 否则 Apply 会把细粒度选择冲掉（勾整个 crate = 几十上百个断点）。
            vscode.postMessage({
                command: 'updateWhitelistCrates',
                enabledCrates: Array.from(enabledCrates),
                functionSymbols: Array.from(traceRoots),
            });
        });
        container.appendChild(applyBtn);
    }

    function renderCrateGroup(container, crateName, crateData, defaultExpanded) {
        const group = document.createElement('div');
        group.className = `crate-group ${crateData.is_user_crate ? 'user-crate' : ''}`;

        const isEnabled = enabledCrates.has(crateName);
        const isExpanded = defaultExpanded;

        // 统计异步/同步函数数量
        const asyncCount = crateData.symbols.filter(s => s.kind === 'async').length;
        const syncCount = crateData.symbols.filter(s => s.kind !== 'async').length;

        // Header
        const header = document.createElement('div');
        header.className = 'crate-group-header';

        const chevron = document.createElement('span');
        chevron.className = `crate-chevron ${isExpanded ? '' : 'collapsed'}`;
        chevron.textContent = '\u25BC'; // ▼

        const checkbox = document.createElement('input');
        checkbox.type = 'checkbox';
        checkbox.checked = isEnabled;
        checkbox.addEventListener('change', (e) => {
            e.stopPropagation();
            if (checkbox.checked) {
                enabledCrates.add(crateName);
            } else {
                enabledCrates.delete(crateName);
            }
        });
        checkbox.addEventListener('click', (e) => e.stopPropagation());

        const nameSpan = document.createElement('span');
        nameSpan.className = 'crate-name';
        nameSpan.textContent = crateName;

        const badge = document.createElement('span');
        badge.className = 'crate-badge';
        // 展示异步/同步数量
        const parts = [];
        if (asyncCount > 0) parts.push(`${asyncCount} async`);
        if (syncCount > 0) parts.push(`${syncCount} sync`);
        badge.textContent = parts.join(', ');

        header.appendChild(chevron);
        header.appendChild(checkbox);
        header.appendChild(nameSpan);
        header.appendChild(badge);

        // Body (collapsible)
        const body = document.createElement('div');
        body.className = `crate-group-body ${isExpanded ? '' : 'collapsed'}`;

        // Toggle expand/collapse on header click
        header.addEventListener('click', () => {
            const isCollapsed = body.classList.contains('collapsed');
            body.classList.toggle('collapsed');
            chevron.classList.toggle('collapsed', !isCollapsed);
        });

        // 先渲染异步函数，再渲染同步函数
        const asyncSymbols = crateData.symbols.filter(s => s.kind === 'async');
        const syncSymbols = crateData.symbols.filter(s => s.kind !== 'async');

        if (asyncSymbols.length > 0) {
            const subLabel = document.createElement('div');
            subLabel.className = 'sub-section-label';
            subLabel.textContent = 'Async';
            body.appendChild(subLabel);
            asyncSymbols.forEach(sym => renderSymbolItem(body, sym));
        }

        if (syncSymbols.length > 0) {
            const subLabel = document.createElement('div');
            subLabel.className = 'sub-section-label';
            subLabel.textContent = 'Sync';
            body.appendChild(subLabel);
            syncSymbols.forEach(sym => renderSymbolItem(body, sym));
        }

        group.appendChild(header);
        group.appendChild(body);
        container.appendChild(group);
    }

    function renderSymbolItem(container, sym) {
        const item = document.createElement('div');
        item.className = 'symbol-item';

        const kindBadge = document.createElement('span');
        kindBadge.className = `symbol-kind-badge ${sym.kind === 'async' ? 'kind-async' : 'kind-sync'}`;
        kindBadge.textContent = sym.kind === 'async' ? 'A' : 'S';

        const label = document.createElement('label');
        label.textContent = sym.name;
        label.title = sym.file ? `${sym.file}:${sym.line || '?'}` : sym.name;

        const actions = document.createElement('div');
        actions.className = 'symbol-actions';

        const traceBtn = document.createElement('button');
        traceBtn.className = 'candidate-btn';
        traceBtn.textContent = 'Trace';
        traceBtn.addEventListener('click', (e) => {
            e.stopPropagation();
            addTraceRoot(sym.name);
            vscode.postMessage({ command: 'trace', symbol: sym.name });
        });

        const locateBtn = document.createElement('button');
        locateBtn.className = 'candidate-btn';
        locateBtn.textContent = 'Locate';
        locateBtn.addEventListener('click', (e) => {
            e.stopPropagation();
            vscode.postMessage({ command: 'locate', symbol: sym.name });
        });

        actions.appendChild(traceBtn);
        actions.appendChild(locateBtn);
        item.appendChild(kindBadge);
        item.appendChild(label);
        item.appendChild(actions);
        container.appendChild(item);
    }

    // -----------------------------------------------------------------------
    // Flat candidates rendering (fallback for old whitelist format)
    // -----------------------------------------------------------------------

    function renderCandidates(candidatesList) {
        const container = document.getElementById('whitelistContainer');
        if (!container) return;
        container.innerHTML = '';

        if (candidatesList.length === 0) {
            container.innerHTML = '<div class="placeholder-text">No candidates. Generate whitelist first.</div>';
            return;
        }

        candidatesList.forEach(symbol => {
            const item = document.createElement('div');
            item.className = 'candidate-item';

            const symbolSpan = document.createElement('span');
            symbolSpan.className = 'candidate-symbol';
            symbolSpan.textContent = symbol;

            const actions = document.createElement('div');
            actions.className = 'candidate-actions';

            const traceBtn = document.createElement('button');
            traceBtn.className = 'candidate-btn';
            traceBtn.textContent = 'Trace';
            traceBtn.addEventListener('click', () => {
                addTraceRoot(symbol);
                vscode.postMessage({ command: 'trace', symbol: symbol });
            });

            const locateBtn = document.createElement('button');
            locateBtn.className = 'candidate-btn';
            locateBtn.textContent = 'Locate';
            locateBtn.addEventListener('click', () => {
                vscode.postMessage({ command: 'locate', symbol: symbol });
            });

            actions.appendChild(traceBtn);
            actions.appendChild(locateBtn);
            item.appendChild(symbolSpan);
            item.appendChild(actions);
            container.appendChild(item);
        });
    }

    // -----------------------------------------------------------------------
    // Message listener
    // -----------------------------------------------------------------------

    window.addEventListener('message', event => {
        const message = event.data;
        switch (message.command) {
            case 'updateTree':
                treeData = message.treeData;
                renderTree(treeData);
                break;
            case 'updateCandidates':
                candidates = message.candidates;
                renderCandidates(candidates);
                break;
            case 'updateGroupedWhitelist':
                groupedWhitelist = message.groupedWhitelist;
                // 默认不选中任何 crate，用户按需开启
                enabledCrates = new Set();
                renderGroupedWhitelist(groupedWhitelist);
                break;
        }
    });

    // Initialize on load
    init();
})();
