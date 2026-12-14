// Ported from code-debug src/mibase.ts (BreakpointGroups class + supporting types)
// Decoupled from MI2DebugSession: uses IDebuggerBackend interface instead of direct session reference.
// SSH support removed (not needed for rust-debugger-DA).

import { DebugProtocol } from "@vscode/debugprotocol";
import { Breakpoint } from "./backend/backend";
import { OsProfiler, SwitchCtx } from "./osProfiler";

export type FunctionString = string;

// Injected interface — only the methods BreakpointGroups actually needs from the session/debugger
export interface IDebuggerBackend {
	clearBreakPoints(source?: string): Promise<any>;
	addBreakPoint(breakpoint: Breakpoint): Promise<[boolean, Breakpoint]>;
	// textAddr: optional load address for the .text section (required by GDB for user-space ELFs)
	addSymbolFile(filepath: string, textAddr?: string): Promise<any>;
	removeSymbolFile(filepath: string): Promise<any>;
	continue(reverse?: boolean): Promise<boolean>;
	sendCliCommand(command: string): Promise<any>;
	sendCommand(command: string): Promise<any>;
}

// Entry returned by breakpointGroupNameToDebugFilePaths.
// Accepts either a plain path string (backward compat) or an object with an optional textAddr.
export type SymbolFileEntry = string | { path: string; textAddr?: string };

// 活跃程序集合的差异插拔：只对"新活跃"插入、对"刚离开"移除（禁止全删全插）。
export function computeActiveSetDiff(prev: Set<string>, next: Set<string>): { insert: string[]; remove: string[] } {
	const insert = [...next].filter(p => !prev.has(p));
	const remove = [...prev].filter(p => !next.has(p));
	return { insert, remove };
}

export interface IBreakpointGroupsSession {
	miDebugger: IDebuggerBackend;
	filePathToBreakpointGroupNames: FunctionString;
	breakpointGroupNameToDebugFilePaths: FunctionString;
	showInformationMessage(msg: string): void;
	// Called after all breakpoints for the new group have been (re-)inserted into GDB.
	// The caller should send BreakpointEvent('changed') for each restored breakpoint.
	onBreakpointsRestored(results: Array<[boolean, Breakpoint]>): void;
	// Crates the user enabled via ardb-update-whitelist. Used to re-apply the
	// user's selection after a group switch regenerates the whitelist.
	getWhitelistEnabledCrates?(): string[];
	// 白名单重建瘦身：组切换时据此决定是否跳过 gen→update→load→trace-user-crate 四连。
	getWhitelistInitializedGroups?(): Set<string>;
	markWhitelistGroupInitialized?(group: string): void;
	isWhitelistDirty?(): boolean;
	clearWhitelistDirty?(): void;
	sendCliCommandAndGetOutput?(command: string): Promise<string>;
	// 写 temp/ardb_ts_diag.log 的排障通道（多核/断点链路排查用）。
	tsDiag?(msg: string): void;
	// OS-mode profiling (experiment B), null when disabled.
	osProfiler?: OsProfiler | null;
}

export class Border {
	filepath?: string;
	line?: number;
	function?: string;
	gdbNumber?: number;  // GDB breakpoint number, set after inserting into GDB
	direction: 'kernel_to_user' | 'user_to_kernel';
	constructor(filepath?: string, line?: number, func?: string, direction: 'kernel_to_user' | 'user_to_kernel' = 'kernel_to_user') {
		this.filepath = filepath;
		this.line = line;
		this.function = func;
		this.direction = direction;
	}
}

export class HookBreakpointJSONFriendly {
	breakpoint!: Breakpoint;
	behavior!: ObjectAsFunction;
}

export type ObjectAsFunction = { body: string; args: string[]; isAsync?: boolean };

export function toFunctionString(obj: ObjectAsFunction): FunctionString {
	const prefix = obj.isAsync ? 'async ' : '';
	return `${prefix}(${obj.args.join(",")}) => { ${obj.body} }`;
}

export function toHookBreakpoint(h: HookBreakpointJSONFriendly): HookBreakpoint {
	return new HookBreakpoint(h.breakpoint, toFunctionString(h.behavior));
}

export class HookBreakpoint {
	breakpoint: Breakpoint;
	behavior: FunctionString;
	gdbNumber?: number;  // GDB breakpoint number, set after inserting into GDB
	constructor(breakpoint: Breakpoint, behavior: FunctionString) {
		this.breakpoint = breakpoint;
		this.behavior = behavior;
	}
}

// use this to get next process name
export class HookBreakpoints {
	private hooks: HookBreakpoint[];
	constructor(hooks: HookBreakpoint[]) {
		this.hooks = hooks;
	}
	// we cannot compare functions so we always override them
	public set(newHook: HookBreakpoint) {
		let hookPositionAlreadyExists = false;
		for (const hook of this.hooks) {
			if (hook.breakpoint.file === newHook.breakpoint.file && hook.breakpoint.line === newHook.breakpoint.line) {
				hookPositionAlreadyExists = true;
				hook.behavior = newHook.behavior;
			}
		}
		if (hookPositionAlreadyExists === false) {
			this.hooks.push(new HookBreakpoint(newHook.breakpoint, newHook.behavior));
		}
	}
	// again, we cannot compare functions, so if linenumber and filepath are the same, the hook will be removed
	public remove(breakpointOfHook: Breakpoint) {
		this.hooks = this.hooks.filter(b => (b.breakpoint.file !== breakpointOfHook.file || b.breakpoint.line !== breakpointOfHook.line));
	}
	[Symbol.iterator](): Iterator<HookBreakpoint> {
		let index = 0;
		const hooks = this.hooks;
		return {
			next(): IteratorResult<HookBreakpoint> {
				if (index < hooks.length) {
					return { done: false, value: hooks[index++] };
				} else {
					return { done: true, value: undefined as any };
				}
			}
		};
	}
}

// we recommend the name of BreakpointGroup to be the full file path of the debugged file
// when one file is sufficient for one BreakpointGroup
class BreakpointGroup {
	name: string;
	setBreakpointsArguments: DebugProtocol.SetBreakpointsArguments[];
	borders?: Border[];
	hooks: HookBreakpoints;
	constructor(name: string, setBreakpointsArguments: DebugProtocol.SetBreakpointsArguments[], hooks: HookBreakpoints, borders?: Border[]) {
		this.name = name;
		this.setBreakpointsArguments = setBreakpointsArguments;
		this.hooks = hooks;
		this.borders = borders;
	}
}

// Manages breakpoint caching, switching symbol files, and breakpoint group transitions.
export class BreakpointGroups {

	protected groups: BreakpointGroup[];
	protected currentBreakpointGroupName: string;
	protected nextBreakpointGroup: string;
	protected readonly session: IBreakpointGroupsSession;
	// [ardb-kernel-trace-once] 内核组断点是否已装过（断点常驻，无需重装）
	protected _kernelTraced: boolean = false;
	// Tracks symbol files already loaded into GDB via add-symbol-file.
	// We never unload them so that breakpoints from all groups stay active simultaneously.
	private loadedSymbolFiles: Set<string> = new Set();
	// [ardb-switch-throttle] 组切换节流：避免系统调用往返触发的切换风暴。
	private _lastSwitchAt = new Map<string, number>();
	private static readonly SWITCH_THROTTLE_MS = 300;
	// Stores user_to_kernel function-based borders so they can be injected into user groups
	// that are created after the borders are registered (e.g. on first setBreakpoints call).
	private pendingUserToKernelFuncBorders: Border[] = [];

	constructor(currentBreakpointGroupName: string, session: IBreakpointGroupsSession, nextBreakpointGroup: string) {
		this.session = session;
		this.groups = [];
		this.groups.push(new BreakpointGroup(currentBreakpointGroupName, [], new HookBreakpoints([]), []));
		this.currentBreakpointGroupName = currentBreakpointGroupName;
		this.nextBreakpointGroup = nextBreakpointGroup;
	}

	// Let GDB remove breakpoints of current breakpoint group
	// but the breakpoints info in current breakpoint group remains unchanged
	public disableCurrentBreakpointGroupBreakpoints() {
		let currentIndex = -1;
		for (let j = 0; j < this.groups.length; j++) {
			if (this.groups[j].name === this.getCurrentBreakpointGroupName()) {
				currentIndex = j;
			}
		}
		if (currentIndex === -1) {
			return;
		}
		this.groups[currentIndex].setBreakpointsArguments.forEach((e) => {
			this.session.miDebugger.clearBreakPoints(e.source.path);
			this.session.showInformationMessage("disableCurrentBreakpointGroupBreakpoints successed. index= " + currentIndex);
		});
	}

	// When a breakpoint is triggered and the address space changes (e.g. kernel => user process),
	// cache the old group's breakpoints, clear them from GDB, unload old symbol files,
	// load new symbol files, and restore new group's breakpoints.
	public updateCurrentBreakpointGroup(updateTo: string, continueAfterUpdate: boolean = false) {
		// [ardb-switch-throttle] 同一组在窗口内重复切换时直接跳过。
		// 状态没变（断点仍在、白名单仍在），重建只会把四连反复打断。
		const now = Date.now();
		const last = this._lastSwitchAt.get(updateTo) ?? 0;
		if (now - last < BreakpointGroups.SWITCH_THROTTLE_MS) {
			// [ardb-switch-throttle] 同一目标组在窗口内重复要求切换：跳过整条重建链。
			// 断点与白名单状态都还在，重建只会把四连反复打断。
			this.session.tsDiag?.(`[ts-diag] switch-throttle: skip "${updateTo}" (${now - last}ms since last)`);
			if (continueAfterUpdate) {
				this.session.miDebugger.continue();
			}
			return;
		}
		this._lastSwitchAt.set(updateTo, now);

		let newIndex = -1;
		for (let i = 0; i < this.groups.length; i++) {
			if (this.groups[i].name === updateTo) {
				newIndex = i;
			}
		}
		if (newIndex === -1) {
			const initialBorders = this.pendingUserToKernelFuncBorders.map(b => new Border(b.filepath, b.line, b.function, b.direction));
			this.groups.push(new BreakpointGroup(updateTo, [], new HookBreakpoints([]), initialBorders));
			newIndex = this.groups.length - 1;
		}
		let oldIndex = -1;
		for (let j = 0; j < this.groups.length; j++) {
			if (this.groups[j].name === this.getCurrentBreakpointGroupName()) {
				oldIndex = j;
			}
		}
		if (oldIndex === -1) {
			this.groups.push(new BreakpointGroup(this.getCurrentBreakpointGroupName(), [], new HookBreakpoints([]), []));
			oldIndex = this.groups.length - 1;
		}

		// Update name immediately so callers see the new group right away.
		this.currentBreakpointGroupName = this.groups[newIndex].name;
		this.session.showInformationMessage("breakpoint group changed to " + updateTo);

		// 0. Save async trace state BEFORE clearing old breakpoints.
		const oldGroupName = this.groups[oldIndex].name;
		const newGroupName = this.groups[newIndex].name;
		const profCtx: SwitchCtx | null = this.session.osProfiler
			? this.session.osProfiler.beginSwitch(oldGroupName, newGroupName)
			: null;

		this.session.showInformationMessage(`[DIAG] updateCurrentBreakpointGroup: ${oldGroupName} → ${newGroupName}`);
		this.session.showInformationMessage(`[DIAG] saving trace state for '${oldGroupName}'...`);

		this.session.miDebugger.sendCliCommand(
			`ardb-save-trace-state ${oldGroupName}`
		).catch(() => { /* best-effort */ }).then(() => {

		this.session.osProfiler?.markStep(profCtx, 'save_state');
		this.session.showInformationMessage(`[DIAG] save done, now switching symbols (clear→unload→load→reinsert)...`);

		const newBpCount = this.groups[newIndex].setBreakpointsArguments.reduce((s, a) => s + (a.breakpoints?.length ?? 0), 0);
		const newFuncBorders = (this.groups[newIndex].borders ?? []).filter(b => b.function !== undefined).map(b => b.function);
		const newFuncHooks = [...this.groups[newIndex].hooks].filter(h => h.breakpoint.function !== undefined).map(h => h.breakpoint.function);
		console.log('[ardb] ', `[DBG] switching to group "${newGroupName}": ${newBpCount} user BPs, func borders=[${newFuncBorders.join(', ')}], func hooks=[${newFuncHooks.join(', ')}]`);
		this.session.tsDiag?.(`[ts-diag] switch-to group="${newGroupName}" newBpCount=${newBpCount} files=[${this.groups[newIndex].setBreakpointsArguments.map(a => a.source.path).join(', ')}]`);

		// [ardb-user-bp-resident-revert] 用户断点常驻的尝试已验证会让断点状态
		// 错乱（重复装载 / 位置不同步），回退到每次切组完整清→装的原有行为。
		const clearOldPromises = this.groups[oldIndex].setBreakpointsArguments.map(
			(e) => this.session.miDebugger.clearBreakPoints(e.source.path)
		);

		// Also delete old group's function-name border breakpoints from GDB.
		// Use the stored GDB number if available; fall back to deleting by name
		// to handle the race where gdbNumber hasn't been set yet.
		const oldFuncBorders = (this.groups[oldIndex].borders ?? []).filter(b => b.function !== undefined);
		const clearOldFuncBorderPromises = oldFuncBorders.map(b => {
			const cmd = b.gdbNumber !== undefined
				? `break-delete ${b.gdbNumber}`
				: `break-delete ${b.function}`;
			return this.session.miDebugger.sendCommand(cmd).catch(() => { });
		});
		oldFuncBorders.forEach(b => { b.gdbNumber = undefined; });

		// NOTE: function-name hook breakpoints are deliberately NOT deleted or
		// re-inserted on group switches. Hooks live on kernel-space functions and
		// are global across all groups — they are inserted once on debug-ready.
		// Deleting/re-inserting them per switch caused duplicates to accumulate
		// (break-delete by function name is not supported by GDB, and the stored
		// gdbNumber was reset before the delete could run).

		// 2. Symbol files are resident: loaded once on first need, never removed.
		//    （符号常驻——每文件仅首次需要时 addSymbolFile 一次，永不 remove。）
		// [ardb-symbol-load] 解析失败要能被看见：此前 launch.json 的 eval 在扩展
		// 进程内返回空时，四连和符号加载都会被静默跳过。
		let newSymbolFiles: SymbolFileEntry[] = [];
		try {
			const resolved = eval(this.session.breakpointGroupNameToDebugFilePaths)(newGroupName);
			newSymbolFiles = Array.isArray(resolved) ? resolved : [];
		} catch (e: any) {
			this.session.showInformationMessage(`[DIAG] symbol-resolve failed for ${newGroupName}: ${e?.message ?? e}`);
		}
		this.session.showInformationMessage(
			`[DIAG] symbol-resolve ${newGroupName}: ${JSON.stringify(newSymbolFiles)}`);

		const toPath = (e: SymbolFileEntry) => typeof e === 'string' ? e : e.path;
		const toTextAddr = (e: SymbolFileEntry) => typeof e === 'string' ? undefined : e.textAddr;

		// [ardb-load-once] 必须跳过重复加载。
		// 重复 add-symbol-file 会让 GDB 触发 new_objfile 事件，进而清空所有
		// 已装断点（含 prewarm 装好的 PollEntryBP），于是 Poll 永远是 0。
		const filesToAdd = newSymbolFiles.filter(e => !this.loadedSymbolFiles.has(toPath(e)));

		return Promise.all([...clearOldPromises, ...clearOldFuncBorderPromises])
			.then(() => {
				this.session.osProfiler?.markStep(profCtx, 'clear_bps');
				return Promise.all(filesToAdd.map(f =>
					this.session.miDebugger.addSymbolFile(toPath(f), toTextAddr(f)).then((ok) => {
						if (ok) this.loadedSymbolFiles.add(toPath(f));
					}).catch(err => {
						console.error('[ardb] addSymbolFile failed:', err);
					})
				));
			})
			.then(() => {
				this.session.osProfiler?.markStep(profCtx, 'load_symbols');
				// 3. Re-insert new group's breakpoints
				const breakpointPromises = this.groups[newIndex].setBreakpointsArguments.map((args) => {
					return this.session.miDebugger.clearBreakPoints(args.source.path).then(
						() => {
							const path = args.source.path;
							const all = args.breakpoints!.map((brk) => {
								return this.session.miDebugger.addBreakPoint({
									file: path,
									line: brk.line,
									condition: brk.condition ?? "",
									countCondition: brk.hitCondition,
									logMessage: brk.logMessage
								});
							});
							return Promise.all(all).then(results => {
								this.session.tsDiag?.(`[ts-diag] reinsert file="${path}" results=[${results.map(([ok, brk]) => `${ok ? 'OK' : (brk?.id ? 'PENDING' : 'FAIL')}#${brk?.id ?? '?'}`).join(', ')}]`);
								return results;
							});
						},
						(_msg) => [] as Array<[boolean, Breakpoint]>
					);
				});

				// Also re-insert new group's function-name border breakpoints into GDB
				const newFuncBorderPromises = (this.groups[newIndex].borders ?? [])
					.filter(b => b.function !== undefined)
					.map(b => this.session.miDebugger.addBreakPoint({ raw: b.function!, condition: '' })
						.then(([ok, brk]) => { if (ok && brk?.id) b.gdbNumber = brk.id; })
						.catch(() => { })
					);

				// NOTE: function-name hook breakpoints are not re-inserted here —
				// they are global (kernel-space) and were inserted once on debug-ready.
				// See the comment on the old-group cleanup above.

				return Promise.all([Promise.all(breakpointPromises), Promise.all(newFuncBorderPromises)])
					.then(([bpResults]) => bpResults);
			})
			.then((nestedResults) => {
				this.session.osProfiler?.markStep(profCtx, 'reinsert_bps');
				// 4. Notify session to send BreakpointEvent('changed') for each restored BP
				const flat = (nestedResults as Array<Array<[boolean, Breakpoint]>>).flat();
				this.session.onBreakpointsRestored(flat);

				// 5. Restore async trace state for the new group.
				// 缺 sendCliCommandAndGetOutput 的旧式 session 退回 sendCliCommand
				// （命令必须照发，仅拿不到输出——restoreOk 判为失败走自愈链条）。
				const send = (cmd: string): Promise<string> =>
					this.session.sendCliCommandAndGetOutput
						? this.session.sendCliCommandAndGetOutput(cmd)
						: this.session.miDebugger.sendCliCommand(cmd).then(() => '').catch(() => '');
				this.session.showInformationMessage(`[DIAG] restoring trace state for '${newGroupName}'...`);
				return send(`ardb-restore-trace-state ${newGroupName}`).catch(() => '')
				.then((restoreOut): any => {   // [ardb-then-any-fix] 该回调内部分支返回 string/Promise<string>/无值混用，显式放宽为 any
					this.session.osProfiler?.markStep(profCtx, 'restore_state');
					// 5.5 白名单重建四连只在「首次进入该用户组」或「用户在 UI 改过
					//     enabled crates（dirty）」时执行；后续切回依赖 restore-trace-state
					//     已恢复的白名单与入口断点，整条链跳过。
					// 用户组探测器：符号常驻后 filesToAdd 仅首次非空，改用
					// "该组是否配置了符号文件"判断是否用户组（内核组无文件）。
					if (newSymbolFiles.length === 0) {
						// [ardb-kernel-trace-once] 内核断点只在首次进入内核组时装一次。
						// 原实现每次切到内核组都重新 trace 所有内核 crate，
						// 实测切组 679 次 × 163 个断点 ≈ 11 万次操作，
						// 直接导致每次停止要等很久。
						// 断点装好后常驻（program="" 不受组切换影响），无需重装。
						if (this._kernelTraced) {
							// [ardb-kernel-trace-once-fix] 返回值类型需与后续 then 链一致（string）
							this.session.tsDiag?.('[ts-diag] kernel-group trace: skipped (already traced)');
							return Promise.resolve('skipped') as Promise<string>;
						}
						// [ardb-kernel-group-trace] 内核组没有符号文件，但仍需装
						// poll 断点——否则切到内核组时 newBpCount=0，等于空切一趟。
						// 对已启用的内核 crate 逐个 trace，装完后内核组也有断点。
						// 内核组只 trace 内核 crate：排除已加载的用户符号文件对应的
						// 程序名（用户 crate 在内核组里没有符号，trace 也无意义）。
						const enabled = this.session.getWhitelistEnabledCrates?.() ?? [];
						const userPrograms = new Set<string>();
						for (const arg of this.groups[newIndex].setBreakpointsArguments ?? []) {
							const base = (arg.source.path || '').split('/').pop() || '';
							if (base) { userPrograms.add(base); }
						}
						for (const oldArg of this.groups[oldIndex].setBreakpointsArguments ?? []) {
							const base = (oldArg.source.path || '').split('/').pop() || '';
							if (base) { userPrograms.add(base); }
						}
						// [ardb-kernel-hot-syscall] 内核组默认追踪热点 syscall 函数。
						// 验证过：pipetest 运行期间内核侧活跃的异步协程就是
						// syscall 处理链；整 crate 80 个断点太慢，精选 4 个即可。
						const kernelCrates = enabled.filter(c => !userPrograms.has(c));
						let chain = Promise.resolve('');
						for (const crate of kernelCrates) {
							chain = chain.then(() =>
								this.session.sendCliCommandAndGetOutput?.(
									`ardb-trace-user-crate ${crate}`) ?? Promise.resolve(''));
						}
						// [ardb-kernel-min-stop] 内核组统一装"最小停靠点"：
						// 只装 handle_syscall 一个断点且只停一次。
						// 手动勾 syscall 会装 80 符号 × 48 实例 = 3840 个断点，必然风暴。
						chain = chain.then(() =>
							this.session.sendCliCommandAndGetOutput?.(
								'ardb-trace-syscall-hot') ?? Promise.resolve(''));
						// [ardb-kernel-trace-void-fix] then 回调需返回 string，
						// 否则整条链被推断成 Promise<void>，与上面的
						// Promise.resolve('skipped') 分支类型冲突。
						return chain.then((lastOut: string) => {
							this._kernelTraced = true;
							this.session.tsDiag?.(
								`[ts-diag] kernel-group trace: DONE crates=[${kernelCrates.join(',')}] hot -> ${String(lastOut).trim().slice(0, 140)}`);
							return String(lastOut ?? '');
						});
					}
					const firstEnter = !this.session.getWhitelistInitializedGroups?.().has(newGroupName);
					const dirty = this.session.isWhitelistDirty?.() ?? false;
					// restore 未成功（saved state 缺失）时不能跳过四连：否则该组的
					// 白名单/入口断点会永久丢失（旧行为靠每次四连自愈）。此时重跑
					// 链条自愈，标记保持幂等。
					const restoreOk = restoreOut.includes('[ARD] restored trace state');
					if (!firstEnter && !dirty && restoreOk) {
						return '';
					}
					this.session.showInformationMessage(`[DIAG] whitelist rebuild (first=${firstEnter}, dirty=${dirty}, restoreOk=${restoreOk})...`);
					return (async () => {
						const outputs: string[] = [];
						if (firstEnter) {
							outputs.push(await send('ardb-gen-whitelist'));
						}
						const crates = [...(this.session.getWhitelistEnabledCrates?.() ?? [])];
						if (newGroupName && !crates.includes(newGroupName)) {
							crates.push(newGroupName);
						}
						const payload = JSON.stringify({ enabled_crates: crates });
						outputs.push(await send(`ardb-update-whitelist ${payload}`));
						outputs.push(await send('ardb-load-whitelist'));
						outputs.push(await send(`ardb-trace-user-crate ${newGroupName}`));

						// 全部成功标志齐了才标记初始化/清 dirty；任一步失败则不标记，
						// 下一次切换重试整条链。
						const all = outputs.join('\n');
						const genOk = !firstEnter || all.includes('[ARD] wrote grouped whitelist:') || all.includes('[ARD] whitelist cache hit');
						const updateOk = all.includes('[ARD] whitelist updated:');
						const traceOk = all.includes('[ARD] trace-user-crate ');
						if (genOk && updateOk && traceOk) {
							this.session.markWhitelistGroupInitialized?.(newGroupName);
							this.session.clearWhitelistDirty?.();
						}
					})().catch(() => { /* best-effort：失败不标记，下次切换重试 */ });
				});
			})
			.then(() => {
				this.session.osProfiler?.markStep(profCtx, 'whitelist_rebuild');
				this.session.osProfiler?.endSwitch(profCtx);
				// 6. Now safe to continue execution
				if (continueAfterUpdate) {
					this.session.miDebugger.continue();
				}
			})
			.catch(err => {
				this.session.osProfiler?.endSwitch(profCtx);
				console.error('[ardb] updateCurrentBreakpointGroup failed:', err);
				if (continueAfterUpdate) {
					this.session.miDebugger.continue();
				}
			});

		});  // end of save-trace-state .then() wrapper
	}

	// there should NOT be a `setCurrentBreakpointGroupName()` because changing the name also
	// requires changing the breakpoint group itself — that's what `updateCurrentBreakpointGroup()` does.
	// 程序名 -> 断点组名映射（缺省同名；将来程序名与组名不一致时用此映射）。
	private programToGroup: Map<string, string> = new Map();

	public programToGroupName(p: string): string {
		return this.programToGroup.get(p) ?? p;
	}

	public getCurrentBreakpointGroupName(): string {
		return this.currentBreakpointGroupName;
	}

	// notice it can return undefined
	public getBreakpointGroupByName(groupName: string): BreakpointGroup | undefined {
		for (const k of this.groups) {
			if (k.name === groupName) {
				return k;
			}
		}
		return undefined;
	}

	// notice it can return undefined
	public getCurrentBreakpointGroup(): BreakpointGroup | undefined {
		const groupName = this.getCurrentBreakpointGroupName();
		for (const k of this.groups) {
			if (k.name === groupName) {
				return k;
			}
		}
		return undefined;
	}

	// [ardb-prewarm-register] 供外部（debug-ready 的预加载）登记已加载的符号文件。
	public markSymbolLoaded(filePath: string): void {
		this.loadedSymbolFiles.add(filePath);
	}

	public getNextBreakpointGroup(): string {
		return this.nextBreakpointGroup;
	}

	public setNextBreakpointGroup(groupName: string) {
		this.nextBreakpointGroup = groupName;
	}

	public getAllBreakpointGroups(): readonly BreakpointGroup[] {
		return this.groups;
	}

	/** Returns true if the named group has at least one user-set breakpoint. */
	public groupHasBreakpoints(groupName: string): boolean {
		const group = this.getBreakpointGroupByName(groupName);
		if (!group) return false;
		return group.setBreakpointsArguments.some(
			args => (args.breakpoints ?? []).length > 0
		);
	}

	// save breakpoint information into a breakpoint group, but NOT let GDB set those breakpoints yet
	public saveBreakpointsToBreakpointGroup(args: DebugProtocol.SetBreakpointsArguments, groupName: string) {
		let found = -1;
		for (let i = 0; i < this.groups.length; i++) {
			if (this.groups[i].name === groupName) {
				found = i;
			}
		}
		if (found === -1) {
			// Inject any pending user_to_kernel function-based borders into the new group.
			const initialBorders = this.pendingUserToKernelFuncBorders.map(b => new Border(b.filepath, b.line, b.function, b.direction));
			this.groups.push(new BreakpointGroup(groupName, [], new HookBreakpoints([]), initialBorders));
			found = this.groups.length - 1;
		}
		let alreadyThere = -1;
		for (let i = 0; i < this.groups[found].setBreakpointsArguments.length; i++) {
			if (this.groups[found].setBreakpointsArguments[i].source.path === args.source.path) {
				this.groups[found].setBreakpointsArguments[i] = args;
				alreadyThere = i;
			}
		}
		if (alreadyThere === -1) {
			this.groups[found].setBreakpointsArguments.push(args);
		}
	}

	public updateBorder(border: Border) {
		// Function-based borders (e.g., { function: "enter_user" }) have no filepath.
		// Assign by direction so each border is only active in the group where it can fire:
		//   kernel_to_user → kernel group (default first group)
		//   user_to_kernel → all non-kernel groups (user groups)
		// This prevents e.g. enter_user (kernel_to_user) from being re-inserted into GDB
		// when switching to a user breakpoint group, which would cause a spurious stop.
		if (!border.filepath) {
			if (border.direction === 'kernel_to_user') {
				// Only the kernel group needs this border
				const kernelGroup = this.groups[0];
				if (kernelGroup) {
					kernelGroup.borders = kernelGroup.borders ?? [];
					kernelGroup.borders.push(border);
				}
			} else {
				// user_to_kernel: add to all non-first groups (user groups).
				// Also stash it so groups created later (on first setBreakpoints call) get it too.
				this.pendingUserToKernelFuncBorders.push(border);
				for (const group of this.groups.slice(1)) {
					group.borders = group.borders ?? [];
					group.borders.push(border);
				}
			}
			return;
		}

		let groupNamesOfBorder: string[];
		if (border.filepath) {
			groupNamesOfBorder = eval(this.session.filePathToBreakpointGroupNames)(border.filepath);
		} else {
			// function-only border: add to the current breakpoint group
			groupNamesOfBorder = [this.getCurrentBreakpointGroupName()];
		}
		for (const groupNameOfBorder of groupNamesOfBorder) {
			let groupExists = false;
			for (const group of this.groups) {
				if (group.name === groupNameOfBorder) {
					groupExists = true;
					group.borders = group.borders ?? [];
					group.borders.push(border);
				}
			}
			if (groupExists === false) {
				this.groups.push(new BreakpointGroup(groupNameOfBorder, [], new HookBreakpoints([]), [border]));
			}
		}
	}

	// breakpoints are still there but they are no longer borders
	public disableBorder(border: Border) {
		// Function-based borders have no filepath — remove from all groups
		if (!border.filepath) {
			for (const group of this.groups) {
				group.borders = [];
			}
			return;
		}

		let groupNamesOfBorder: string[];
		if (border.filepath) {
			groupNamesOfBorder = eval(this.session.filePathToBreakpointGroupNames)(border.filepath);
		} else {
			groupNamesOfBorder = [this.getCurrentBreakpointGroupName()];
		}
		for (const groupNameOfBorder of groupNamesOfBorder) {
			for (const group of this.groups) {
				if (group.name === groupNameOfBorder) {
					group.borders = [];
				}
			}
		}
	}

	public updateHookBreakpoint(hook: HookBreakpointJSONFriendly) {
		let groupNames: string[];
		if (hook.breakpoint.file) {
			groupNames = eval(this.session.filePathToBreakpointGroupNames)(hook.breakpoint.file);
		} else {
			// function-only hook: add to the current breakpoint group
			groupNames = [this.getCurrentBreakpointGroupName()];
		}
		for (const groupName of groupNames) {
			let groupExists = false;
			for (const existingGroup of this.groups) {
				if (existingGroup.name === groupName) {
					groupExists = true;
					existingGroup.hooks.set(toHookBreakpoint(hook));
				}
			}
			if (groupExists === false) {
				this.groups.push(new BreakpointGroup(groupName, [], new HookBreakpoints([toHookBreakpoint(hook)]), undefined));
			}
		}
	}

	// the breakpoints are still set, but they will no longer trigger user-defined behavior.
	public disableHookBreakpoint(hook: HookBreakpointJSONFriendly) {
		let groupNames: string[];
		if (hook.breakpoint.file) {
			groupNames = eval(this.session.filePathToBreakpointGroupNames)(hook.breakpoint.file);
		} else {
			// function-only hook: add to the current breakpoint group
			groupNames = [this.getCurrentBreakpointGroupName()];
		}
		for (const groupName of groupNames) {
			for (const existingGroup of this.groups) {
				if (existingGroup.name === groupName) {
					existingGroup.hooks.remove(hook.breakpoint);
				}
			}
		}
	}

	// only used for reset
	public removeAllBreakpoints() {
		this.groups = [];
	}
}
