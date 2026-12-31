"""Project production exits to Kova VCs at the native effect boundary.

Keep the caller's branches, returns and order. Inline the registered cleanup
at the potentially nonlocal exit, and replace opaque operations with effects
on a per-owner ledger. Unrecognised operations in a slice stay in the input
and must type-check and verify. No execution of native code is inferred.
"""

import re


def read_source(path):
    # Keep strings intact, including URLs, and never credit commented-out calls.
    return re.sub(r'"(?:[^"\\]|\\.)*"|//[^\n]*|/\*.*?\*/',
                  lambda m: m[0] if m[0].startswith('"') else " ",
                  path.read_text(), flags=re.DOTALL)


def block(text, marker):
    """Return the balanced block following a unique declaration or branch."""
    if text.count(marker) != 1:
        raise ValueError(marker)
    start = text.index("{", text.index(marker) + len(marker))
    depth = 1
    for token in re.finditer(r'"(?:[^"\\]|\\.)*"|[{}]', text[start + 1:]):
        depth += (token[0] == "{") - (token[0] == "}")
        if not depth:
            return text[start + 1:start + 1 + token.start()].strip()
    raise ValueError(marker)


def lower(text, effects):
    # Apply each effect once per occurrence, without rewriting its expansion.
    pattern = "|".join(map(re.escape, sorted(effects, key=len, reverse=True)))
    return re.sub(pattern, lambda m: effects[m[0]], text)


def obligation(name, fields, args, post, body):
    # All counters are local to this exit. 'ordered' is sticky on violations.
    names = fields.split()
    members = ", ".join(f"{key}: i64" for key in names)
    initial = " && ".join(f"s.{key} == 0" for key in names)
    return f"""
struct State_{name} {{ ordered: bool, {members} }}
@requires(s.ordered && {initial})
@ensures(s.ordered && {post})
fn {name}(mut s: State_{name}, {args}) {{
{body}
}}
"""


def interrupt(callback):
    # Runtime cleanup pops the guard before invoking its callback. A missing
    # registration leaves the non-local exit without cleanup.
    return f"""
    if unwind {{
        if s.armed == 1 {{
            s.armed -= 1
            {callback}
        }}
        return
    }}
"""


def task_exit(source):
    drain = lower(block(source, "fn drain_and_destroy_scope("), {
        "let guard = unsafe { ptr_load[ScopeCleanup](address, 0) }": "",
        "keel_vthread_scope_destroy(guard.scope)": "s.drained += 1",
        "keel_coro_unpin_freeze()": "s.ordered = s.ordered && s.drained == 1; s.pins -= 1",
        "__free_state(address)": "s.ordered = s.ordered && s.pins == 0; s.freed += 1",
    })
    register = block(source, "fn register_scope_cleanup(")
    callback = lower(block(register, "let entry:"), {"drain_and_destroy_scope(context_address)": drain})
    push = lower(register[register.index("unsafe { ptr_store"):], {
        'unsafe { ptr_store[extern "C" fn(i64, i32) -> void](address, 0, entry) }': "s.callback += 1",
        "let code = unsafe { ptr_load[i64](address, 0) }": "",
        "keel_cleanup_push(address, 3, code, address)": "s.armed += s.callback",
    })
    # Begin at the native create result, with a live guard allocation.
    caller = block(source, "fn with_task_scope_handle[T]")
    body = lower(caller[caller.index("if handle == 0"):], {
        "handle == 0": "!created",
        "__free_state(guard)": "s.freed += 1",
        "bound >= 0 && unsafe { keel_vthread_is_closing(manager) }": "closing",
        "return Err(SpawnErr.ShuttingDown)": "return",
        "return Err(SpawnErr.Other)": "return",
        "let mut children = TaskScope { handle: handle, manager: manager, guarded: true }": "",
        """ptr_store[ScopeCleanup](guard, 0, ScopeCleanup {
            previous: 0, callback: 0, context_address: 0, kind: 0, armed: 0, scope: handle
        })""": "s.installed += 1",
        "keel_coro_pin_freeze()": "s.pins += 1",
        "register_scope_cleanup(guard)": push,
        "let binding = if bound == 0 { 0 } else { inline_deadline().__push(bound) }": "",
        "let result = body(children)": "s.ordered = s.ordered && s.pins == 1 && s.armed == 1 && s.installed == 1\n" + interrupt(callback),
        "if binding != 0 { Local[i64].__pop(binding) }": "",
        "keel_cleanup_pop(guard)": "s.armed -= 1",
        "scope_handoff(mut children)": "s.ordered = s.ordered && s.armed == 0 && s.drained == 0; s.handoff += 1",
        "drain_and_destroy_scope(guard)": drain,
        "return Ok(move result)": "return",
    })
    return obligation("task_exit", "pins callback installed armed handoff drained freed",
                      "created: bool, closing: bool, unwind: bool",
                      "s.armed == 0 && s.pins == 0 && s.freed == 1 && "
                      "s.drained == (if created { 1 } else { 0 }) && "
                      "s.handoff == (if created && !unwind { 1 } else { 0 })", body)


def pool_slot(source):
    # One arbitrary slot visited by clear. An occupied slot must be invalid
    # and out of the live count before control reaches user Drop.
    recycle = lower(block(source, "fn bump_and_recycle("), {
        "let cur = pool_meta_gen(self.meta_addr, idx)": "",
        "let next: u32 = handle_core.recycle(cur)": "s.advanced += 1",
        "pool_meta_store_gen(self.meta_addr, idx, next)": "s.generation += 1",
        "pool_meta_store_flags(self.meta_addr, idx, 0)": "s.vacant += 1",
        "next != 0": "!exhausted",
        "pool_meta_store_next_free(self.meta_addr, idx, self.free_head)": "s.linked += 1",
        "self.free_head = idx": "s.reused += 1",
        "pool_meta_store_next_free(self.meta_addr, idx, POOL_FREE_NONE)": "",
        "self.retired += 1": "s.retired += 1",
    })
    visit = block(block(source, "fn clear("), "while i < self.slot_count")
    body = lower(visit, {
        "let idx = builtin.truncate[u32](i)": "",
        "let flags = pool_meta_flags(self.meta_addr, idx)": "",
        "(flags & POOL_FLAG_OCCUPIED) != 0": "occupied",
        "let slot = pool_slot_ptr[T](self.data_addr, idx)": "",
        "let item = unsafe { *slot }": "",
        "self.bump_and_recycle(idx)": recycle,
        "self.live_len -= 1": "s.removed += 1",
        "drop(move item)": "s.ordered = s.ordered && s.vacant == 1 && s.generation == 1 && s.removed == 1; s.dropped += 1",
        "i += 1": "",
    })
    return obligation("pool_slot", "advanced generation vacant linked reused retired removed dropped",
                      "occupied: bool, exhausted: bool",
                      "s.dropped == (if occupied { 1 } else { 0 }) && s.removed == s.dropped && "
                      "s.advanced == s.dropped && s.generation == s.dropped && s.vacant == s.dropped && "
                      "s.linked == s.reused && s.reused == (if occupied && !exhausted { 1 } else { 0 }) && "
                      "s.retired == (if occupied && exhausted { 1 } else { 0 })", body)


def pool_exit(source):
    release = lower(block(source, "fn release_storage("), {
        "self.meta_addr != 0": "meta",
        "self.data_raw != 0": "data",
        "__free_ledger_sized(self.ledger, self.meta_addr, pool_meta_alloc_bytes(self.cap))":
            "s.ordered = s.ordered && s.cleared == 1; s.metadata += 1",
        "__free_ledger_sized(self.ledger, self.data_raw, pool_data_alloc_bytes[T](self.cap))":
            "s.ordered = s.ordered && s.cleared == 1; s.payload += 1",
        "__ledger_raw_release(self.ledger)": (
            "s.ordered = s.ordered && s.cleared == 1 && (!meta || s.metadata == 1) && "
            "(!data || s.payload == 1); s.ledger += 1"),
    })
    owner = block(source, "Drop for ObjectPool[T]")
    cleanup = block(owner, "let release:")
    callback = lower(cleanup, {
        "let remaining = ptr.from_addr[*mut ObjectPool[T]](address)": "",
        "(*remaining).clear()": "s.cleared += 1",
        "(*remaining).release_storage()": release,
    })
    # On trap, the interrupted clear has removed the trapping slot. The
    # callback must finish the still-owned suffix before freeing storage.
    body = lower(owner[owner.index("let mut guard"):owner.index("let ObjectPool {")], {
        "let mut guard: [4]u64 = [0; 4]": "",
        "let node = unsafe { builtin.addr(builtin.stack_addr(guard)) }": "",
        "keel_cleanup_register_owned(node, release, builtin.addr(builtin.stack_addr(pool)))": "s.armed += 1",
        "pool.clear()": interrupt(callback) + "s.cleared += 1",
        "keel_cleanup_remove(node)": "s.armed -= 1",
        "pool.release_storage()": release,
    })
    return obligation("pool_exit", "armed cleared metadata payload ledger", "unwind: bool, meta: bool, data: bool",
                      "s.armed == 0 && s.cleared == 1 && s.ledger == 1 && "
                      "s.metadata == (if meta { 1 } else { 0 }) && s.payload == (if data { 1 } else { 0 })", body)


def arena_exit(source, outer=False):
    storage = lower(block(source, "fn scope_state_destroy_storage("), {
        "let ledger = (*state).ledger": "",
        "let arena_id = (*state).kova_obs_arena_id": "",
        "let first = (*state).first": "",
        "let initial = (*state).initial": "",
        "let hard = scope_pressure(ledger) == PressureLevel.HardLimitExceeded": "",
        "let _ = scope_trim(arena_id, first, initial, initial, ledger, hard)": "s.trimmed += 1",
        "__pool_release(arena_id, ledger, first, initial + SCOPE_CHUNK_HDR, hard)":
            "s.ordered = s.ordered && s.drops == 1 && s.trimmed == 1; s.chunks += 1",
        **{f"(*state).{field} = 0": "" for field in
           ("completed_used", "cur_ptr", "chunk_start")},
        "__ledger_raw_release(ledger)": "s.ordered = s.ordered && s.chunks == 1; s.ledger += 1",
        "(*state).reserved = 0": "s.reserved_reset += 1",
        "(*state).activated = 0": "s.active_reset += 1",
        "(*state).ledger = 0": "s.unlinked += 1",
        "(*state).alive = false": "s.dead += 1",
        "(*state).refcount -= 1": "s.ordered = s.ordered && s.dead == 1 && s.ledger == 1; s.refs += 1",
        "(*state).refcount == 0": "last",
        "__free_state(builtin.lossy_to[i64](builtin.addr(state)))": "s.freed += 1",
    })
    state = "state" if outer else "self.state"
    owner = block(source, "fn scope_arena_drop_unwind(") if outer else block(block(source, "Drop for ScopeArena "), "fn drop(")
    if outer:
        owner = owner.removeprefix("unsafe {").removesuffix("}")
    cleanup = block(owner, "let destroy_cb:")
    callback = lower(cleanup, {
        "scope_state_destroy_storage(unsafe { ptr.from_addr[*mut ScopeArenaState](st_addr) })": storage,
    })
    body = lower(owner[:owner.index("let destroy_cb:")] + owner[owner.index("let mut guard:"):], {
        f"scope_invalidate(mut *{state})": "s.invalidated += 1",
        f"let drops = unsafe {{ (*{state}).drops }}": "",
        "let drops = (*state).drops": "",
        f"(*{state}).drops = 0": "s.detached += 1",
        "let ambient_handle = unsafe { (*self.state).ambient_handle }": "",
        "let ambient_handle = (*state).ambient_handle": "",
        f"(*{state}).ambient_handle = 0": "",
        "audit_arena_tracking_active()": "false",
        "scope_arena_drop_audit(self.name, self.state)": "",
        "ambient_handle != 0": "ambient",
        "keel_scope_arena_mem_handle_destroy(ambient_handle)": "s.handle += 1",
        "let mut guard: [4]u64 = [0; 4]": "",
        "let guard_node = unsafe { builtin.addr(builtin.stack_addr(guard)) }": "",
        "let guard_node = builtin.addr(builtin.stack_addr(guard))": "",
        f"keel_cleanup_register_owned(guard_node, destroy_cb, builtin.addr({state}))": "s.armed += 1",
        "scope_run_drops(drops)": "s.ordered = s.ordered && s.invalidated == 1 && s.detached == 1; s.drops += 1\n" + interrupt(callback),
        "keel_cleanup_remove(guard_node)": "s.armed -= 1",
        f"scope_state_destroy_storage({state})": storage,
    })
    if outer:
        # Follow the registration made before the scoped callback. On a trap
        # the runtime takes the node instead of executing the normal defer.
        scoped = block(source, "fn scope_arena_run_scoped[R]")
        on_trap = lower(block(scoped, "let drop_cb:"), {
            "scope_arena_drop_unwind(unsafe { ptr.from_addr[*mut ScopeArenaState](st_addr) })": body,
        })
        body = lower(scoped[scoped.index("let mut guard:"):], {
            "let mut guard: [4]u64 = [0; 4]": "",
            "let guard_node = unsafe { builtin.addr(builtin.stack_addr(guard)) }": "",
            "keel_cleanup_register_owned(guard_node, drop_cb, builtin.addr(state))": "s.armed += 1",
            "defer unsafe { keel_cleanup_remove(guard_node) }": "",
            "return with (mem: mgr) { f() }": "if s.armed == 1 { s.armed -= 1; " + on_trap + " }",
        })
    return obligation("arena_unwind" if outer else "arena_exit",
                      "invalidated detached armed drops trimmed chunks ledger refs freed handle reserved_reset active_reset unlinked dead",
                      "unwind: bool, last: bool, ambient: bool",
                      "s.armed == 0 && s.drops == 1 && s.trimmed == 1 && s.chunks == 1 && s.ledger == 1 && "
                      "s.reserved_reset == 1 && s.active_reset == 1 && s.unlinked == 1 && s.dead == 1 && "
                      "s.refs == 1 && s.freed == (if last { 1 } else { 0 }) && s.handle == (if ambient { 1 } else { 0 })", body)


def dma_exit(source, orphan=False):
    destructor = block(block(source, "Drop for ArenaDmaBuffer "), "fn drop(")
    unpin = lower(destructor, {
        "let ArenaDmaBuffer { arena, data, size: _size } = move self": "",
        'assert_msg(unsafe { kova_arena_dma_unpin(arena, data) }, "E0981: arena DMA pin was already released")':
            "s.ordered = s.ordered && s.taken == 1; s.unpinned += 1",
    })
    effects = {
        "let owner = unsafe { ptr_load[DmaOwner](node, 0) }": "s.taken += 1",
        "__free_state(node)": "s.ordered = s.ordered && s.taken == 1; s.freed += 1",
    }
    if orphan:
        abandoned = block(block(source, "Drop for DmaTransfer "), "fn drop(")
        body = lower(abandoned, {
            "let _ = dma_depart(self.signal)": "s.departed += 1",
            "self.node != 0": "true",
            "dma_abandon(self.node)": "s.registered += 1",
        })
        finish = lower(block(source, "fn dma_finish_orphan("), {
            "let owner = dma_claimed_owner(node)": "s.taken += 1",
            "drop(move owner)": unpin,
            "dma_unlink_claimed(node)": "s.ordered = s.ordered && s.unpinned == 1; s.unlinked += 1",
            "__free_state(node)": "s.ordered = s.ordered && s.unlinked == 1; s.freed += 1",
        })
        body += "\n" + lower(block(source, "fn complete_orphan("), {
            "dma_finish_orphan(node)": finish,
            "let node = dma_take_orphan(completion, 0)": "let found = matches && s.registered == 1",
            "if node == 0 { return false }": "if !found { return }",
            "return true": "return",
        })
        return obligation("orphan_exit", "registered departed taken freed unpinned unlinked", "matches: bool",
                          "s.registered == 1 && s.departed == 1 && s.taken == (if matches { 1 } else { 0 }) && "
                          "s.unlinked == s.taken && s.freed == s.taken && s.unpinned == s.taken", body)
    cancel = lower(block(source, "fn cancel(mut self,"), {
        "self.phase = DmaTransferState.OrphanedCanceling": "s.detached += 1",
        "return IoTransferErr[ArenaDmaBuffer].CanceledInFlight(error)": "",
    })
    body = "if cancelled { " + cancel + " }\n" + lower(block(source, "fn complete(move self,"), {
        **effects,
        "dma_matches(self.operation, completion.operation)": "matches",
        "return Err(move self)": "return",
        "let DmaTransfer { signal, node, operation: _operation, phase } = move self": "",
        "let DmaOwner { next: _next, operation: _id, arena: _arena, claiming: _claiming, buffer: move buffer } = move owner": "",
        "let cancelled = match phase { .OrphanedCanceling => true, _ => false }": "",
        "if !dma_return_pin(cancelled, dma_depart(signal))":
            "s.departed += 1; if !(s.detached == 0 && !gone)",
        "(move buffer).drop()": unpin,
        "return Ok(None)": "return",
        "return Ok(Some(move buffer))": "s.returned += 1",
    })
    return obligation("dma_exit", "detached taken freed departed unpinned returned", "matches: bool, cancelled: bool, gone: bool",
                      "s.detached == (if cancelled { 1 } else { 0 }) && s.departed == s.taken && "
                      "s.taken == (if matches { 1 } else { 0 }) && s.freed == s.taken && "
                      "s.unpinned == (if matches && (cancelled || gone) { 1 } else { 0 }) && "
                      "s.unpinned + s.returned == s.taken", body)


def split_defers(caller):
    """Extract the outer release and free defers used by the task entries."""
    deferred = []

    def save(match):
        deferred.append(match[1])
        return ""

    caller = re.sub(r"defer (__free_state\(address\)|\{(?:[^{}]|\{(?:[^{}]|\{[^{}]*\})*\})*\})",
                    save, caller)
    return caller, "\n".join(reversed(deferred))


def worker_exit(source):
    def entry(name):
        caller, deferred = split_defers(block(source, f"fn {name}("))
        # Both cancellation before dispatch and return from run owe the
        # same registered defers. The internal wrapper runs even on cancel.
        return lower(caller + "\n" + deferred, {
            "let limiter = unsafe { ptr_load[TaskDescriptor](address, 0) }.limiter": "",
            "let job = unsafe { ptr_load[TaskBody](address, 0) }": "s.taken += 1",
            "if is_cancelled() { return }": "if cancel { " + lower(deferred, cleanup) + "; return }",
            "let TaskBody { body: run, limiter: _ } = move job": "",
            "run()": "s.ran += 1",
            **cleanup,
        })

    cleanup = {
        "limiter != 0": "limited",
        "limit_release_held(limiter)": "s.held += 1",
        "__free_state(address)": "s.ordered = s.ordered && (!limited || s.held == 1); s.freed += 1",
    }
    body = "if wrapper { " + entry("run_task_always") + " } else { " + entry("run_task") + " }"
    return obligation("worker_exit", "taken ran held freed", "wrapper: bool, limited: bool, cancel: bool",
                      "s.taken == 1 && s.ran == (if wrapper || !cancel { 1 } else { 0 }) && "
                      "s.freed == 1 && s.held == (if limited { 1 } else { 0 })", body)


def reserve_exit(source):
    owner = block(source[source.index("fn owner(self) -> i64"):], "fn try_spawn_permit[Payload]")
    body = lower(owner, {
        "let state = self.state.raw()": "",
        "limit_reserve_reserved(state)": "admitted",
        "return Err(SpawnErr.Overloaded)": "return",
        "let permit = reserve_permit[Payload](self.owner(), self.scope != 0, state) catch error": "if failed",
        "limit_release_reserved(state)": "s.released += 1",
        "return Err(error)": "return",
        "return Ok(move permit)": "s.transferred += 1",
    })
    return obligation("reserve_exit", "released transferred", "admitted: bool, failed: bool",
                      "s.released == (if admitted && failed { 1 } else { 0 }) && "
                      "s.transferred == (if admitted && !failed { 1 } else { 0 })", body)


def permit_exit(source, cancelled=False):
    # Lower lexical defers in LIFO order. A cancelled initialized body has
    # not been published, so it still owes the reserved (not held) slot.
    name = "release_permit_canceled" if cancelled else "release_permit"
    caller = block(source, f"fn {name}(")
    caller, deferred = split_defers(caller)
    held = block(source, "fn limit_release_held(")
    reserved = block(source, "fn limit_release_reserved(")
    body = lower(caller + "\n" + deferred, {
        "let header = unsafe { ptr_load[ReservedJob](address, 0) }": "",
        "header.limiter != 0": "limited",
        "drop_unclaimed(initialized, header.claimed)": "initialized && !claimed",
        "drop_unclaimed(true, header.claimed)": "true",
        "let unused = unsafe { ptr_load[TaskBody](address + builtin.size_of[ReservedJob](), 0) }": "s.dropped += 1",
        "limit_release_held(header.limiter)": held,
        "limit_release_reserved(header.limiter)": reserved,
        "__free_state(address)": "s.ordered = s.ordered && (!limited || s.held + s.reserved == 1); s.freed += 1",
    })
    body = lower(body, {
        "limit_release_permit(address, false)": "s.held += 1",
        "limit_release_permit(address, true)": "s.reserved += 1",
    })
    if cancelled:
        commit = lower(block(source, "fn limit_commit_reserved("), {
            "let reserved = atomic_fetch_sub_u64(builtin.lossy_to[usize](address + LIMIT_RESERVED_OFF), 1)":
                "s.consumed += 1",
            'assert_msg(reserved > 0, "LimitMgr: missing reservation")': "",
            "let _ = atomic_fetch_add_u64(builtin.lossy_to[usize](address + LIMIT_HELD_OFF), 1)":
                "s.acquired += 1",
            "let _ = atomic_fetch_add_u64(builtin.lossy_to[usize](address + LIMIT_ADMITTED_OFF), 1)":
                "s.admitted += 1",
        })
        body = lower(block(source, "fn spawn_with_permit("), {
            "let SpawnPermit { handle: handle } = move self": "",
            "let slot = handle + builtin.size_of[ReservedJob]()": "",
            "ptr_store[TaskBody](slot, 0, TaskBody { body: move body, limiter: 0 })": "s.initialized += 1",
            "is_cancelled()": "cancel",
            "kova_sl_permit_resolve(handle, false)": "s.aborted += 1",
            "release_permit_canceled(handle)": "s.ordered = s.ordered && s.aborted == 1; " + body,
            "let limiter = unsafe { ptr_load[ReservedJob](handle, 0) }.limiter": "",
            "limiter != 0": "limited",
            "limit_commit_reserved(limiter)": commit,
            "kova_sl_permit_resolve(handle, true)":
                "s.ordered = s.ordered && (!limited || s.acquired == 1); s.published += 1",
        })
        return obligation("cancel_exit", "initialized aborted dropped held reserved freed consumed acquired admitted published",
                          "limited: bool, cancel: bool",
                          "s.initialized == 1 && s.aborted == (if cancel { 1 } else { 0 }) && "
                          "s.freed == s.aborted && s.dropped == s.aborted && s.held == 0 && "
                          "s.reserved == (if limited && cancel { 1 } else { 0 }) && "
                          "s.published == (if cancel { 0 } else { 1 }) && "
                          "s.consumed == (if limited && !cancel { 1 } else { 0 }) && "
                          "s.acquired == s.consumed && s.admitted == s.consumed", body)
    abort = lower(block(source, "fn abort_permit("), {
        "kova_sl_permit_resolve(address, false)": "s.aborted += 1",
        "release_permit(address, false)": "s.ordered = s.ordered && s.aborted == 1; " + body,
    })
    abandoned = lower(block(block(source, "Drop for SpawnPermit[Payload]"), "fn drop("), {
        "let SpawnPermit { handle: handle } = move self": "",
        "abort_permit(handle)": abort,
    })
    done = block(block(source, "fn reserve_permit[Payload]"), "let done: PermitEntry")
    completed = lower(done, {"release_permit(job, true)": body})
    body = "if initialized { " + completed + " } else { " + abandoned + " }"
    return obligation("permit_exit", "aborted dropped held reserved freed", "limited: bool, initialized: bool, claimed: bool",
                      "s.aborted == (if initialized { 0 } else { 1 }) && "
                      "s.freed == 1 && s.dropped == (if initialized && !claimed { 1 } else { 0 }) && "
                      "s.held == (if limited && initialized { 1 } else { 0 }) && "
                      "s.reserved == (if limited && !initialized { 1 } else { 0 })", body)


def limiter_exit(source):
    # Project one CAS attempt. A failed attempt ends this step at the
    # observed-word reload, still owing the lease and the slot credit.
    owner = block(source, "fn limit_release_permit(")
    slow = block(block(source, "fn limit_release_slow("), "while true")
    shared = {
        "let avail = cur & LIMIT_PERMIT_MASK": "",
        'assert_msg(avail < max_c, "LimitMgr permit overflow")': "",
        "cur = observed": "s.retried += 1; return",
    }
    slow = lower(slow, {
        **shared,
        "let waiters = atomic_load_u64(builtin.lossy_to[usize](address + LIMIT_WAITERS_OFF), .Acquire)": "",
        "let next_flags = if waiters != 0 { LIMIT_WAITERS_BIT } else { 0 }": "",
        "let next = manager_lemmas.return_slot(avail, max_c) | next_flags": "s.prepared += 1",
        "if atomic_cmpxchg_u64_raw(permits_addr, cur, next, out) {":
            "if success { s.credited += s.prepared;",
        "break": "s.finished += 1",
        "cur = observed": "if s.finished == 0 { s.retried += 1; return }",
    })
    exit_lease = lower(block(source, "fn limit_exit("), {
        "limit_exit_n(address, 1)": "s.ordered = s.ordered && s.credited == 1; s.exited += 1",
    })
    prefix = owner[:owner.index("let permits_addr")]
    body = lower(prefix + block(owner, "while true"), {
        **shared,
        "let counter_off = if from_reserved { LIMIT_RESERVED_OFF } else { LIMIT_HELD_OFF }": "",
        "let _ = atomic_fetch_sub_u64(builtin.lossy_to[usize](address + counter_off), 1)": "s.debit += 1",
        "(cur & LIMIT_WAITERS_BIT) != 0": "waiters",
        "limit_release_slow(address)": slow,
        "limit_exit(address)": exit_lease,
        "if atomic_cmpxchg_u64_raw(permits_addr, cur, manager_lemmas.return_slot(avail, max_c), out) {":
            "if success { s.credited += 1;",
    })
    return obligation("limiter_exit", "debit prepared credited finished exited retried", "waiters: bool, success: bool",
                      "s.finished == (if waiters && success { 1 } else { 0 }) && "
                      "s.debit == 1 && s.credited == (if success { 1 } else { 0 }) && "
                      "s.exited == s.credited && s.retried == (if success { 0 } else { 1 })", body)


def ticket_drop(source):
    # A spent ticket has no node to queue. A live ticket publishes the
    # preallocated node only on a successful release CAS.
    owner = block(block(source, "Drop for DebtTicket "), "fn drop(")
    body = lower(owner[:owner.index("while true")] + block(owner, "while true"), {
        "self.origin == 0": "spent",
        "let head = builtin.lossy_to[usize](self.origin)": "",
        "let old = atomic_load_i64(head, .Relaxed)": "",
        """ptr_store[Retirement](self.node, 0, Retirement {
                next: old, id: self.unique_ticket_id, generation: self.generation, amount: self.amount })""":
            "s.prepared += 1",
        "if atomic_cmpxchg_i64_relaxed_failure(head, old, self.node, 0, .Release) {":
            "if success { s.ordered = s.ordered && s.prepared == 1; s.queued += 1;",
    })
    return obligation("ticket_drop", "prepared queued", "spent: bool, success: bool",
                      "s.prepared == (if spent { 0 } else { 1 }) && "
                      "s.queued == (if !spent && success { 1 } else { 0 })", body)


def debt_exit(source):
    # One arbitrary valid retirement in a detached batch. The empty batch
    # must still go through reconciliation before the terminal zero check.
    settle = block(source, "fn settle_live(")
    settled = lower(settle, {
        "let Some(entry) = s.live.get(id) else { return false }": "s.lookup += 1",
        "if entry[0] != amount { return false }": "s.checked += 1",
        "let _ = s.live.remove(id)": "s.removed += 1",
        "discharge_amount(mut s.view, amount, retired)": "s.ordered = s.ordered && s.removed == 1; s.paid += 1",
        "return true": "",
    })
    batch = block(source, "fn reconcile(")
    step = lower(block(batch[batch.index("while node != 0 {"):], "while node != 0"), {
        "let item = unsafe { ptr_load[Retirement](node, 0) }": "",
        "let retired = item.generation < s.view.generation": "",
        "let settled = settle_live(mut s, item.id, item.amount, retired)": settled,
        "assert(settled)": "",
        "__free_state(node)": "s.ordered = s.ordered && s.paid == 1; s.nodes += 1",
        "node = item.next": "",
    })
    body = lower(block(source, "fn destroy(move self)"), {
        "let spare = self.state.with_lock[i64](|mut s| {": "",
        "reconcile(mut s)": "s.reconciled += 1; if queued { " + step + " }",
        "assert(s.view.outstanding == 0 && s.view.retired_outstanding == 0)":
            "s.ordered = s.ordered && s.reconciled == 1 && (!queued || s.paid == 1); s.zero_check += 1",
        "return s.spare": "",
        "})": "",
        "spare != 0": "spare",
        "__free_state(spare)": "s.spares += 1",
        "self.state.destroy()": "s.ordered = s.ordered && s.zero_check == 1; s.destroyed += 1",
        "__free_state(self.origin)": "s.ordered = s.ordered && s.destroyed == 1; s.freed += 1",
    })
    return obligation("debt_exit", "lookup checked removed paid nodes reconciled zero_check spares destroyed freed",
                      "queued: bool, spare: bool", "s.reconciled == 1 && s.zero_check == 1 && s.destroyed == 1 && "
                      "s.freed == 1 && s.spares == (if spare { 1 } else { 0 }) && s.nodes == (if queued { 1 } else { 0 }) && "
                      "s.lookup == s.nodes && s.checked == s.nodes && s.removed == s.nodes && s.paid == s.nodes", body)
