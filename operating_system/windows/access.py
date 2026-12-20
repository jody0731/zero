"""Per-launch restricting identities and narrowly scoped, reversible filesystem grants."""

from contextlib import ExitStack, contextmanager
import ctypes as c
from ctypes import wintypes as w
from functools import cache, lru_cache
from itertools import combinations
import threading
import time
import os
import re
from pathlib import Path
import secrets

from operating_system.windows import api, files, locks
from operating_system.windows.files import get_security


POINTER = api.POINTER
TOKEN_QUERY, TOKEN_DUPLICATE, TOKEN_ASSIGN_PRIMARY, TOKEN_ADJUST_DEFAULT = 8, 2, 1, 0x80
DISABLE_MAX_PRIVILEGE, LUA_TOKEN, WRITE_RESTRICTED = 1, 4, 8
DACL_SECURITY_INFORMATION = 4
SE_FILE_OBJECT = 1
GRANT_ACCESS, DENY_ACCESS = 1, 3
INHERIT_ONLY_ACE = 0x08
INHERITED_ACE = 0x10
SE_DACL_PROTECTED = 0x1000
RESTRICTED_CODE = "S-1-5-12"
READ = 0x120089
READ_EXECUTE = 0x1200A9
MODIFY = 0x1301BF
WRITE_DATA = 0xD0156
ALL = 0x1F01FF
TOKEN_IS_APP_CONTAINER = 29
TOKEN_LOGON_SID = 28


class Trustee(c.Structure):
    _fields_ = [("multiple", POINTER), ("operation", w.DWORD), ("form", w.DWORD),
                ("kind", w.DWORD), ("name", POINTER)]


class ExplicitAccess(c.Structure):
    _fields_ = [("rights", w.DWORD), ("mode", w.DWORD), ("inheritance", w.DWORD),
                ("trustee", Trustee)]


class SidAttributes(c.Structure):
    _fields_ = [("sid", POINTER), ("attributes", w.DWORD)]


class LogonGroup(c.Structure):
    _fields_ = [("count", w.DWORD), ("group", SidAttributes)]


sid_from_text = api.function(api.security, "ConvertStringSidToSidW", w.BOOL, w.LPCWSTR, POINTER)
set_security = api.function(api.security, "SetNamedSecurityInfoW", w.DWORD,
                            w.LPCWSTR, w.DWORD, w.DWORD, *([POINTER] * 4))
set_entries = api.function(api.security, "SetEntriesInAclW", w.DWORD,
                           w.DWORD, POINTER, POINTER, POINTER)
control = api.function(api.security, "GetSecurityDescriptorControl", w.BOOL, POINTER, POINTER, POINTER)
delete_ace = api.function(api.security, "DeleteAce", w.BOOL, POINTER, w.DWORD)
equal_sid = api.function(api.security, "EqualSid", w.BOOL, POINTER, POINTER)
restrict_token = api.function(api.security, "CreateRestrictedToken", w.BOOL, w.HANDLE, w.DWORD,
                              w.DWORD, POINTER, w.DWORD, POINTER, w.DWORD, POINTER, POINTER)
restricted = api.function(api.security, "IsTokenRestricted", w.BOOL, w.HANDLE)
userenv = c.WinDLL("userenv", use_last_error=True)
create_profile = api.function(userenv, "CreateAppContainerProfile", c.c_long,
                              w.LPCWSTR, w.LPCWSTR, w.LPCWSTR, POINTER, w.DWORD, POINTER)
delete_profile = api.function(userenv, "DeleteAppContainerProfile", c.c_long, w.LPCWSTR)
free_sid = api.function(api.security, "FreeSid", POINTER, POINTER)


user32 = c.WinDLL("user32", use_last_error=True)
create_desktop = api.function(user32, "CreateDesktopW", w.HANDLE, w.LPCWSTR,
                              POINTER, POINTER, w.DWORD, w.DWORD, POINTER)
close_desktop = api.function(user32, "CloseDesktop", w.BOOL, w.HANDLE)
get_dacl = api.function(api.security, "GetSecurityDescriptorDacl", w.BOOL, POINTER,
                        POINTER, POINTER, POINTER)
set_token_info = api.function(api.security, "SetTokenInformation", w.BOOL, w.HANDLE,
                              c.c_int, POINTER, w.DWORD)
group_enabled = api.function(api.security, "CheckTokenMembership", w.BOOL, w.HANDLE, POINTER, POINTER)


def descriptor(stack, rules):
    value = POINTER()
    api.checked(api.descriptor_from_text("D:P" + rules, 1, c.byref(value), None))
    stack.callback(api.local_free, value)
    return value


def isolated_desktop(stack, capability):
    """Only this caller and its confined child may open this non-interactive desktop."""
    name = "zero-" + secrets.token_hex(12)
    policy = descriptor(stack, f"(A;;GA;;;{api.user_sid()})(A;;0x000201ff;;;{api.sid_text(capability)})")
    attributes = api.SecurityAttributes(c.sizeof(api.SecurityAttributes), policy, False)
    handle = api.handle(create_desktop(name, None, None, 0, 0x000F01FF, c.byref(attributes)))
    stack.callback(close_desktop, handle)
    return name


def object_permissions(stack, token, logon):
    # Allow the logon to use the process's own IPC objects and restrict implicit owner rights.
    policy = descriptor(stack, f"(A;;GA;;;{api.sid_text(logon)})(A;;RC;;;OW)")
    present, default, acl = w.BOOL(), w.BOOL(), POINTER()
    api.checked(get_dacl(policy, c.byref(present), c.byref(acl), c.byref(default)))
    if not present.value or not acl:
        raise PermissionError("The command needs a private object access list.")
    api.checked(set_token_info(token, 6, c.byref(acl), c.sizeof(acl)))


def check_result(result):
    if result:
        raise c.WinError(result)


def sid(stack, name):
    value = POINTER()
    api.checked(sid_from_text(name, c.byref(value)))
    stack.callback(api.local_free, value)
    return value.value


def token_info(token, kind):
    size = w.DWORD()
    api.token_information(token, kind, None, 0, c.byref(size))
    data = c.create_string_buffer(size.value)
    api.checked(api.token_information(token, kind, data, size, c.byref(size)))
    return data


def own_token(stack, process, rights):
    token = w.HANDLE()
    api.checked(api.open_token(process, rights, c.byref(token)))
    stack.callback(api.close_handle, token)
    return token


def check_token(process, *, container):
    with ExitStack() as stack:
        token = own_token(stack, process, TOKEN_QUERY)
        inside = bool(w.DWORD.from_buffer(token_info(token, TOKEN_IS_APP_CONTAINER)).value)
        if inside != container or (not inside and not restricted(token)):
            raise PermissionError("The command token did not receive its restrictions.")


# Restricting SIDs participate only in write checks. Use enabled logon
# attributes for read views. Equal-size positive membership sets mean a
# child can only shed access by disabling more groups. User, Users, Everyone
# and Authenticated Users keep their ordinary host filesystem grants.
VIEW_GROUPS = ("S-1-5-15", "S-1-5-113", "S-1-5-64-10", "S-1-2-1", "S-1-18-1",
               "S-1-5-4", "S-1-5-6", "S-1-5-3", "S-1-5-14")


@cache
def view_groups():
    with ExitStack() as stack:
        result = []
        for name in VIEW_GROUPS:
            enabled = w.BOOL()
            api.checked(group_enabled(None, sid(stack, name), c.byref(enabled)))
            if enabled:
                result.append(name)
        return tuple(result)


_available = threading.Condition()
_views = {}


@contextmanager
def read_view(plan):
    shared = frozenset(path.resolve() for path in plan.readable
                       if any(path.resolve().is_relative_to(root.resolve()) for root in plan.hidden))
    if not shared:
        yield ()
        return
    groups = view_groups()
    # A shared view always has the first group. Commands without shares can
    # keep the rest of their logon memberships, including the TLS logon type.
    marker = groups[:1] if len(groups) >= 3 else ()
    pool = groups[len(marker):]
    masks = tuple(marker + chosen for chosen in combinations(pool, max(1, len(pool) // 2)))
    if not masks:
        raise PermissionError("This logon has no Windows read identities for private shares.")
    with _available:
        def reserve_view():
            if shared in _views:
                return _views[shared]
            used = {mask for mask, _ in _views.values()}
            return next(((mask, 0) for mask in masks if mask not in used), None)
        slot = _available.wait_for(reserve_view, 30)
        if not slot:
            raise TimeoutError("Timed out waiting for a Windows private read view.")
        mask, count = slot
        _views[shared] = mask, count + 1
    try:
        yield mask
    finally:
        with _available:
            _, count = _views[shared]
            if count == 1:
                del _views[shared]
                _available.notify_all()
            else:
                _views[shared] = mask, count - 1


def restrict(stack, *, host_reads=False, view=()):
    rights = TOKEN_QUERY | TOKEN_DUPLICATE | TOKEN_ASSIGN_PRIMARY | TOKEN_ADJUST_DEFAULT
    original = own_token(stack, api.current_process(), rights)
    capability = sid(stack, "S-1-5-21-" + "-".join(str(secrets.randbits(32)) for _ in range(4)))
    logon = token_info(original, TOKEN_LOGON_SID)
    group = LogonGroup.from_buffer(logon)
    if group.count != 1:
        raise PermissionError("Unable to identify the active Windows logon.")
    flags = DISABLE_MAX_PRIVILEGE | LUA_TOKEN | WRITE_RESTRICTED
    # The normal check retains the user and Authenticated Users (S-1-5-11).
    # Repeating either in the write check would authorize every user-writable
    # folder, including a whole volume with an inherited Modify grant.
    identities = [capability, group.group.sid]
    # System libraries and the window station also check the built-in groups.
    identities.extend(sid(stack, name) for name in ("S-1-1-0", "S-1-5-32-545", RESTRICTED_CODE))
    entries = (SidAttributes * len(identities))(*(SidAttributes(item, 0) for item in identities))
    token = w.HANDLE()
    disabled_names = []
    if not host_reads:
        groups = view_groups()
        hidden = groups[:1] if not view and len(groups) >= 3 else [s for s in groups if s not in view]
        disabled_names = [api.LOCAL, *hidden]
    disabled = (SidAttributes * len(disabled_names))(*(
        SidAttributes(sid(stack, name), 0) for name in disabled_names
    ))
    if not host_reads:
        enabled = w.BOOL()
        api.checked(group_enabled(None, disabled[0].sid, c.byref(enabled)))
        if not enabled:
            raise PermissionError("Windows confinement requires a local logon.")
    api.checked(restrict_token(original, flags, len(disabled), disabled,
                               0, None, len(entries), entries, c.byref(token)))
    stack.callback(api.close_handle, token)
    object_permissions(stack, token, group.group.sid)
    return token, capability


def app_container(stack):
    name = "Zero.Command." + secrets.token_hex(12)
    value = POINTER()
    check_result(create_profile(name, name, name, None, 0, c.byref(value)))
    stack.callback(delete_profile, name)
    stack.callback(free_sid, value)
    return value.value


@cache
def engine_reader():
    """A named AppContainer capability for read-only installed code, never user data."""
    derive = api.function(c.WinDLL("KernelBase", use_last_error=True),
                          "DeriveCapabilitySidsFromName", w.BOOL, w.LPCWSTR, *([POINTER] * 4))
    groups, capabilities = c.POINTER(POINTER)(), c.POINTER(POINTER)()
    group_count, count = w.DWORD(), w.DWORD()
    api.checked(derive("Zero.Engine.Read", c.byref(groups), c.byref(group_count),
                       c.byref(capabilities), c.byref(count)))
    try:
        if count.value != 1:
            raise PermissionError("Expected one Windows engine reader capability.")
        return api.sid_text(capabilities[0])
    finally:
        for array, size in ((groups, group_count.value), (capabilities, count.value)):
            for i in range(size):
                api.local_free(array[i])
            api.local_free(array)


@contextmanager
def acl_writer():
    name = "Local\\zero-command-acl-" + api.user_sid()
    with api.owner_only() as attributes:
        handle = api.handle(locks.create_mutex(attributes, False, name))
    try:
        if api.wait_for(handle, 30000) not in (0, 0x80):
            raise TimeoutError("Timed out updating command permissions.")
        try:
            yield
        finally:
            api.checked(locks.release_mutex(handle))
    finally:
        api.close_handle(handle)


def file_security(operation, path, *args):
    # Windows propagates ACL changes through descendants. Retry only transient
    # access and sharing conflicts, under the same writer, never the command.
    for delay in (0.005, 0.015, 0.04, None):
        error = operation(str(path), *args)
        if error not in (5, 32, 33) or delay is None:
            check_result(error)
            return
        time.sleep(delay)


@contextmanager
def permissions(path):
    owner, dacl = POINTER(), POINTER()
    file_security(get_security, path, SE_FILE_OBJECT, DACL_SECURITY_INFORMATION,
                  None, None, c.byref(dacl), None, c.byref(owner))
    try:
        if not dacl:
            raise PermissionError(f"No existing access list for {path}.")
        yield owner, dacl
    finally:
        api.local_free(owner)


def entries(acl):
    # Walk backwards so that deleting the current ACE preserves the remaining indices.
    count = w.WORD.from_address(acl.value + 4).value
    for index in reversed(range(count)):
        entry = POINTER()
        api.checked(files.get_ace(acl, index, c.byref(entry)))
        kind, flags = (c.c_ubyte * 2).from_address(entry.value)
        yield index, kind, flags, entry.value


def readable_engine_code(path):
    # Installed runtimes already inherit read access. Avoid propagating and
    # then revoking an identical grant over every library for every launch.
    with permissions(path) as (_, acl):
        for _, kind, flags, entry in entries(acl):
            if kind == 0 and not flags & INHERIT_ONLY_ACE and api.sid_text(entry + 8) == engine_reader():
                return w.DWORD.from_address(entry + 4).value & READ_EXECUTE == READ_EXECUTE
    return False


def needs_explicit_rule(path):
    # An existing explicit grant wins over a subsequent inherited denial.
    with permissions(path) as (descriptor, acl):
        flags, revision = w.WORD(), w.DWORD()
        api.checked(control(descriptor, c.byref(flags), c.byref(revision)))
        return bool(flags.value & SE_DACL_PROTECTED) or any(
            not flags & INHERITED_ACE and kind != 1 for _, kind, flags, _ in entries(acl)
        )


def independent_children(folder, exceptions):
    # Avoid walking junctions. The plan includes the canonical paths of the actual covers.
    with os.scandir(folder) as children:
        for child in children:
            path = Path(child.path)
            if path in exceptions:
                continue
            try:
                if child.stat(follow_symlinks=False).st_file_attributes & 0x400:
                    continue
                if needs_explicit_rule(path):
                    yield path
                if child.is_dir(follow_symlinks=False):
                    yield from independent_children(path, exceptions)
            except FileNotFoundError:
                continue


def publish(path, acl, inheritance=0):
    file_security(set_security, path, SE_FILE_OBJECT, DACL_SECURITY_INFORMATION | inheritance,
                  None, None, acl, None)


def revoke(path, capability):
    """Remove only our explicit grants and denials. Leave other active launches intact."""
    try:
        with acl_writer(), permissions(path) as (_, acl):
            changed = False
            for index, kind, flags, entry in entries(acl):
                if kind in (0, 1, ALLOW_CALLBACK) and not flags & INHERITED_ACE and equal_sid(entry + 8, capability):
                    api.checked(delete_ace(acl, index))
                    changed = True
            if changed:
                publish(path, acl)
    except FileNotFoundError:
        pass


def change(path, identities, mode, rights):
    """Publish related rules together. Windows propagates each ACL write to descendants."""
    with acl_writer(), permissions(path) as (_, acl):
        changed = POINTER()
        inheritance = 3 if path.is_dir() else 0
        rules = (ExplicitAccess * len(identities))(*(
            ExplicitAccess(rights, mode, inheritance, Trustee(name=identity)) for identity in identities
        ))
        check_result(set_entries(len(rules), rules, acl, c.byref(changed)))
        try:
            publish(path, changed)
        finally:
            api.local_free(changed)


# A write-restricted token checks its restricting SIDs only for writes. Keep
# the user's normal read grants everywhere except the instance. There, allow
# reads only to the original local logon. The child has LOCAL disabled for
# grants and cannot re-enable a deny-only group.
ALLOW_CALLBACK = 9
PROTECT = 0x80000000
UNPROTECT = 0x20000000
SID_LENGTH = api.function(api.security, "GetLengthSid", w.DWORD, POINTER)
initialize_acl = api.function(api.security, "InitializeAcl", w.BOOL, POINTER, w.DWORD, w.DWORD)
add_ace = api.function(api.security, "AddAce", w.BOOL, POINTER, w.DWORD, w.DWORD, POINTER, w.DWORD)


@lru_cache(maxsize=64)
def local_condition(views=()):
    """Let Windows encode the condition rather than parsing or formatting user ACLs."""
    with ExitStack() as stack:
        terms = [api.LOCAL_CONDITION]
        for view in views:
            terms.append("(" + " && ".join(f"(Member_of {{SID({s})}})" for s in view) + ")")
        condition = "(" + " || ".join(terms) + ")" if views else terms[0]
        policy = descriptor(stack, f"(XA;;FA;;;WD;{condition})")
        present, default, acl = w.BOOL(), w.BOOL(), POINTER()
        api.checked(get_dacl(policy, c.byref(present), c.byref(acl), c.byref(default)))
        _, _, _, entry = next(entries(acl))
        start = 8 + SID_LENGTH(entry + 8)
        return c.string_at(entry + start, w.WORD.from_address(entry + 2).value - start)


@cache
def fence_pattern():
    """Match only our Windows-encoded LOCAL || view || ... expressions.

    Windows serializes successive disjunctions in postfix order. Derive
    complete operands from the native encoder, including the OR operator.
    The previous logon may have had a different set of enabled groups.
    """
    start = local_condition().rstrip(b"\0")

    # MS-DTYP 2.4.4.17.7. Match whole membership tokens including their SIDs.
    conjunction, disjunction = b"\xa0", b"\xa1"

    def member(group):
        encoded = local_condition(((group,),)).rstrip(b"\0")
        if not encoded.startswith(start) or not encoded.endswith(disjunction):
            raise PermissionError("Unrecognized Windows condition encoding.")
        return re.escape(encoded[len(start):-1])

    # A second LOCAL term preserves the pre-fence inheritance policy across
    # process death. A third marks an inherited ACE. Neither grants new access.
    local = b"(" + member(api.LOCAL) + disjunction + b")?"
    groups = list(map(member, VIEW_GROUPS))
    # A mask is an ordered subset of these groups. After its first member
    # each additional member must be followed by exactly one AND.
    masks = [first + b"".join(b"(?:" + other + conjunction + b")?" for other in groups[i+1:])
             for i, first in enumerate(groups)]
    view = b"(?:" + b"|".join(masks) + b")" + disjunction
    return re.compile(re.escape(start) + local * 2 + b"(?:" + view + b")*")


def original_grant(data, end):
    """Recover a grant even when a dead process took its restore map with it."""
    if data[0] != ALLOW_CALLBACK:
        return data, False
    condition = data[end:]
    inherited = bool(data[1] & INHERITED_ACE)
    inherit = inherited
    if condition != local_condition():
        match = fence_pattern().fullmatch(condition.rstrip(b"\0"))
        if not match or len(condition) - match.end() > 3:
            raise PermissionError("Unsupported conditional grant in the instance directory.")
        inherit |= bool(match[1])
        inherited |= bool(match[2])
    flags = data[1] | (INHERITED_ACE if inherited else 0)
    return bytes((0, flags)) + end.to_bytes(2, "little") + data[4:end], inherit


def local_access(acl, restore, views, *, protected=True):
    """Restrict existing grants without changing their trustees, rights or order."""
    rules = []
    wrapped = {}
    for _, kind, flags, entry in entries(acl):
        size = w.WORD.from_address(entry + 2).value
        data = c.string_at(entry, size)
        if kind in (0, ALLOW_CALLBACK):
            end = 8 + SID_LENGTH(entry + 8)
            original = restore.get(data[:1] + data[2:])
            if original is None:
                original, _ = original_grant(data, end)
            data = original
            if views is not None:
                marks = 0 if protected else 2 if original[1] & INHERITED_ACE else 1
                condition = local_condition(((api.LOCAL,),) * marks + views)
                data = (bytes((ALLOW_CALLBACK, original[1])) + (end + len(condition)).to_bytes(2, "little")
                        + original[4:end] + condition)
                wrapped[data[:1] + data[2:]] = original
        elif views is not None and kind not in (1, 10):
            raise PermissionError("Unsupported access entry in the instance directory.")
        rules.append(data)
    length = 8 + sum(map(len, rules))
    result = c.create_string_buffer(length)
    api.checked(initialize_acl(result, length, 4))
    for data in reversed(rules):
        api.checked(add_ace(result, 4, 0xffffffff, data, len(data)))
    return result, wrapped


def protected_acl(descriptor):
    flags, revision = w.WORD(), w.DWORD()
    api.checked(control(descriptor, c.byref(flags), c.byref(revision)))
    return bool(flags.value & SE_DACL_PROTECTED)


# Each view is shared by live launchers under the same ACL writer lock.
_read_fences = {}


def initial_protection(descriptor, acl):
    # Recover at first acquisition under acl_writer, before assigning a
    # new view. Never reset an intentionally protected private directory.
    if not protected_acl(descriptor):
        return False
    for _, kind, _, entry in entries(acl):
        if kind == ALLOW_CALLBACK:
            data = c.string_at(entry, w.WORD.from_address(entry + 2).value)
            _, inherit = original_grant(data, 8 + SID_LENGTH(entry + 8))
            if inherit:
                return False
    return True


def update_read_fence(path, view, delta):
    with permissions(path) as (descriptor, acl):
        if path in _read_fences:
            users, protected, changes = _read_fences[path]
        else:
            users, protected, changes = {}, initial_protection(descriptor, acl), {}
        before = tuple(sorted(v for v in users if v))
        users = dict(users)
        users[view] = users.get(view, 0) + delta
        if not users[view]:
            del users[view]
        after = tuple(sorted(v for v in users if v))
        if not users or path not in _read_fences or before != after:
            filtered, changes = local_access(acl, changes, after if users else None, protected=protected)
            publish(path, filtered, PROTECT if users or protected else UNPROTECT)
        if users:
            _read_fences[path] = users, protected, changes
        else:
            del _read_fences[path]


def release_read_fence(path, view):
    with acl_writer():
        try:
            update_read_fence(path, view, -1)
        except FileNotFoundError:
            _read_fences.pop(path, None)


def read_fence(stack, path, view=()):
    update_read_fence(path, view, 1)
    stack.callback(release_read_fence, path, view)


DELETE_ON_CLOSE = 0x04000000
HIDDEN = 0x2


def hold_admin_config(stack, path):
    """Protect a missing optional config in the verified external Git admin directory."""
    flags = files.OPEN_REPARSE_POINT
    if path.exists():
        handle = api.handle(api.create_file(str(path), 0, files.SHARE_READ_WRITE_DELETE, None,
                                            files.OPEN_EXISTING, flags, None))
    else:
        with api.owner_only() as attributes:
            handle = api.handle(api.create_file(
                str(path), files.DELETE, files.SHARE_READ_WRITE_DELETE, attributes,
                files.CREATE_NEW, flags | DELETE_ON_CLOSE | HIDDEN, None,
            ))
    stack.callback(api.close_handle, handle)


def apply(stack, capability, plan, *, container, toolchain=(), view=()):
    # Discovery of independent ACLs and publication are one mutation.
    with acl_writer():
        _apply(stack, capability, plan, container=container, toolchain=toolchain, view=view)


def _apply(stack, capability, plan, *, container, toolchain, view):
    """Outer permissions apply first. Explicit child ACLs narrow or restore access."""
    if plan.writable is None and not container:
        return
    rules = {}
    hidden = tuple(path.resolve() for path in plan.hidden)
    custody = tuple(path.resolve() for path in plan.custody)
    restored = tuple(path.resolve() for path in plan.readable)

    def visible(target):
        if any(target.is_relative_to(root) for root in custody):
            return False
        return all(
            not target.is_relative_to(root) or any(
                share != root and share.is_relative_to(root) and target.is_relative_to(share)
                for share in restored
            )
            for root in hidden
        )

    def rule(path, mode, rights):
        target = Path(os.path.realpath(path))
        # Even a read grant or write-only denial below a cover would exempt
        # that path from the recursive denial of independently secured files.
        if rights != ALL and not visible(target):
            return
        if target == target.parent:
            if mode == GRANT_ACCESS and rights == READ_EXECUTE:
                return
            raise PermissionError("A command ACL must name a directory below the volume root.")
        if target.exists():
            rules[target] = mode, rights

    for path in (*plan.early_covers, *hidden, *custody):
        rule(path, DENY_ACCESS, ALL)
    for path in (*toolchain, plan.workspace, *restored, *plan.runtime):
        rule(path, GRANT_ACCESS, READ_EXECUTE)
    # AppContainer has no ambient read grant for the user's documents.
    # A reader can request a file, never a containing folder or an exception
    # to the instance covers. Only declared shares can reopen a hidden path.
    if container and plan.reader and plan.reader_file:
        target = plan.reader_file.resolve()
        if not visible(target):
            raise PermissionError("A document reader cannot open a covered instance file.")
        if target.is_file():
            rule(target, GRANT_ACCESS, READ)
    for root in {wt.common_dir for wt in plan.worktrees}:
        rule(root, DENY_ACCESS, WRITE_DATA)
    for path in plan.write_roots or ():
        rule(path, GRANT_ACCESS, MODIFY)
    for path in plan.protected:
        if any(path == wt.admin_dir / "config.worktree" for wt in plan.worktrees):
            hold_admin_config(stack, path)
        rule(path, DENY_ACCESS, WRITE_DATA)
    for path in (*plan.checkouts, *(target for _, target in plan.inputs)):
        rule(path, DENY_ACCESS, WRITE_DATA)
    # Inheritance may be disabled by a private credential, session or settings writer.
    boundaries = frozenset(rules)
    for path, (mode, rights) in tuple(rules.items()):
        if mode == DENY_ACCESS and path.is_dir():
            for child in independent_children(path, boundaries):
                rules[child] = mode, rights
    if not container and not plan.host_reads:
        # Fix the existing ACLs of declared shares before restricting their parent.
        for path in restored:
            if path.exists() and visible(path) and any(path.is_relative_to(root) for root in hidden):
                read_fence(stack, path, view)
        for path, (mode, rights) in sorted(rules.items(), key=lambda item: -len(item[0].parts)):
            if mode == DENY_ACCESS and rights == ALL:
                read_fence(stack, path)
    for path, (mode, rights) in sorted(rules.items(), key=lambda item: len(item[0].parts)):
        # WRITE_RESTRICTED retains the host's normal read grants. Avoid a
        # recursive ACL write for a read-only view of an existing checkout.
        try:
            if rights == READ_EXECUTE and (not container or readable_engine_code(path)):
                continue
            change(path, (capability,), mode, rights)
        except PermissionError:
            # An optional PATH entry can be installed by another account.
            # Let Windows decide whether that tool can run. A denied read
            # grant must never discard a cover or change the process token.
            if (mode == GRANT_ACCESS and rights == READ_EXECUTE and path in toolchain
                    and path not in (plan.workspace, *restored, *plan.runtime)):
                continue
            raise
        stack.callback(revoke, path, capability)
