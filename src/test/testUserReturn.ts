import { strict as assert } from 'assert';
import { insertBorder, IDebuggerBackend } from '../breakpointGroups';
import { MI2 } from '../backend/mi2';
import { OSStateMachine, OSStates, OSEvents, DebuggerActions, stateTransition } from '../OSStateMachine';

const [next, actions] = stateTransition(OSStateMachine, {status: OSStates.kernel},
    {type: OSEvents.USER_RETURN_CONFIRMED});
assert.equal(next.status, OSStates.user);
assert.deepEqual(actions, [{type: DebuggerActions.low_level_switch_breakpoint_group_to_high_level}]);
const [fallback] = stateTransition(OSStateMachine, {status: OSStates.kernel},
    {type: OSEvents.AT_KERNEL_TO_USER_BORDER});
assert.equal(fallback.status, OSStates.kernel_single_step_to_user);

const name = 'taskctx::arch::riscv::TrapFrame::user_return';
async function test() {
    const commands: string[] = [];
    const mi = Object.create(MI2.prototype);
    mi.sendCommand = async (command: string) => {
        commands.push(command);
        return {result: (key: string) => key === 'depth' ? '3' : []};
    };
    await mi.getStack(0, 1, 7);
    assert.deepEqual(commands, ['stack-list-frames --thread 7 0 0']);
    await mi.getStack(1, 10, 7);
    assert.deepEqual(commands.slice(1), ['stack-info-depth --thread 7', 'stack-list-frames --thread 7 1 2']);

    const calls: string[] = [];
    const backend = {
        async sendCliCommand(command: string) { calls.push(command); },
        async addBreakPoint(bp: {raw: string}) { calls.push(bp.raw); return [true, bp]; }
    } as unknown as IDebuggerBackend;
    await insertBorder(backend, name);
    await insertBorder(backend, 'user_task_top');
    await insertBorder(backend, name);
    assert.match(calls[0], /user_return/);
    assert.deepEqual(calls.slice(1), ['*$ardb_user_return', 'user_task_top', '*$ardb_user_return']);
    await insertBorder({ ...backend }, name);
    assert.equal(calls[4], calls[0]);
    assert.equal(calls[5], '*$ardb_user_return');
}
test().catch(error => { console.error(error); process.exitCode = 1; });
