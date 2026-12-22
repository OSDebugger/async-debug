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
	singleUserSymbols?: boolean;
	onSwitchFailure?(): void;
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

// user_return 的入口仍保留上一次陷入时的 sepc。每个 GDB 会话只解析一次，
// 切组重装时复用地址，保留原函数名供状态机匹配。
export const RISCV_USER_RETURN = 'taskctx::arch::riscv::TrapFrame::user_return';
const resolvedReturns = new WeakSet<IDebuggerBackend>();

export async function insertBorder(backend: IDebuggerBackend, name: string): Promise<[boolean, Breakpoint]> {
	let raw = name;
	if (name === RISCV_USER_RETURN) {
		if (!resolvedReturns.has(backend)) {
			await backend.sendCliCommand('python import async_rust_debugger.user_return as ur; ur.resolve()');
			resolvedReturns.add(backend);
		}
		raw = '*$ardb_user_return';
	}
	return backend.addBreakPoint({ raw, condition: '' });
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
	// Tracks symbol files already loaded into GDB via add-symbol-file.
	// Single-user targets evict the previous user ELF only when another program takes over.
	private loadedSymbolFiles: Set<string> = new Set();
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

		// 1. Clear old group's breakpoints from GDB (parallel, order doesn't matter)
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

		// 2. Returning to the kernel (empty list) keeps user symbols resident.
		const newSymbolFiles: SymbolFileEntry[] = eval(this.session.breakpointGroupNameToDebugFilePaths)(newGroupName);

		const toPath = (e: SymbolFileEntry) => typeof e === 'string' ? e : e.path;
		const toTextAddr = (e: SymbolFileEntry) => typeof e === 'string' ? undefined : e.textAddr;

		const wanted = new Set(newSymbolFiles.map(toPath));
		const obsolete = this.session.singleUserSymbols && wanted.size
			? computeActiveSetDiff(this.loadedSymbolFiles, wanted).remove : [];
		const filesToAdd = newSymbolFiles.filter(e => !this.loadedSymbolFiles.has(toPath(e)));

		return Promise.all([...clearOldPromises, ...clearOldFuncBorderPromises])
			.then(() => {
				this.session.osProfiler?.markStep(profCtx, 'clear_bps');
				return Promise.all(obsolete.map(async file => {
					if (!await this.session.miDebugger.removeSymbolFile(file)) {
						throw new Error('Cannot remove overlapping user symbols: ' + file);
					}
					this.loadedSymbolFiles.delete(file);
				}));
			})
			.then(() => {
				return Promise.all(filesToAdd.map(f =>
					this.session.miDebugger.addSymbolFile(toPath(f), toTextAddr(f)).then((ok) => {
						if (ok) this.loadedSymbolFiles.add(toPath(f));
						else if (this.session.singleUserSymbols) throw new Error("Cannot load " + toPath(f));
					}).catch(err => {
						if (this.session.singleUserSymbols) throw err;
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
					.map(b => insertBorder(this.session.miDebugger, b.function!)
						.then(([ok, brk]) => {
							if (!ok || !brk?.id) throw new Error('Missing border ' + b.function);
							b.gdbNumber = brk.id;
						})
						.catch(err => { if (this.session.singleUserSymbols) throw err; })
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
				.then((restoreOut) => {
					this.session.osProfiler?.markStep(profCtx, 'restore_state');
					// 5.5 白名单重建四连只在「首次进入该用户组」或「用户在 UI 改过
					//     enabled crates（dirty）」时执行；后续切回依赖 restore-trace-state
					//     已恢复的白名单与入口断点，整条链跳过。
					// 用户组探测器：符号常驻后 filesToAdd 仅首次非空，改用
					// "该组是否配置了符号文件"判断是否用户组（内核组无文件）。
					if (newSymbolFiles.length === 0) {
						return;
					}
					const firstEnter = !this.session.getWhitelistInitializedGroups?.().has(newGroupName);
					const dirty = this.session.isWhitelistDirty?.() ?? false;
					// restore 未成功（saved state 缺失）时不能跳过四连：否则该组的
					// 白名单/入口断点会永久丢失（旧行为靠每次四连自愈）。此时重跑
					// 链条自愈，标记保持幂等。
					const restoreOk = restoreOut.includes('[ARD] restored trace state');
					if (!firstEnter && !dirty && restoreOk) {
						return;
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
				if (this.session.singleUserSymbols) {
					this.session.showInformationMessage('[ARD] 切换失败，目标已暂停：' + String(err));
					this.session.onSwitchFailure?.();
					return;
				}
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
