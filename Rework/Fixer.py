import enum
import re
from luaparser import ast, astnodes

LIMIT = 150
TABLE = "_L"
SRC = "clean_input.luau"
DST = "output.luau"

LONG_OPEN = re.compile(r'\[(=*)\[')
LONG_COMMENT_OPEN = re.compile(r'--\[(=*)\[')


def strip_comments(code):
    out = []
    i = 0
    n = len(code)
    while i < n:
        c = code[i]

        # Комментарии: --[[ ... ]] или -- до конца строки
        if code.startswith('--', i):
            m = LONG_COMMENT_OPEN.match(code, i)
            if m:
                close = ']' + m.group(1) + ']'
                end = code.find(close, m.end())
                i = n if end == -1 else end + len(close)
            else:
                end = code.find('\n', i)
                i = n if end == -1 else end  # перевод строки оставляем
            continue

        # Длинные строки [[ ... ]] — копируем как есть
        m = LONG_OPEN.match(code, i)
        if m:
            close = ']' + m.group(1) + ']'
            end = code.find(close, m.end())
            j = n if end == -1 else end + len(close)
            out.append(code[i:j])
            i = j
            continue

        # Короткие строки "..." и '...' — копируем как есть, с учётом экранирования
        if c in ('"', "'"):
            j = i + 1
            while j < n and code[j] != c:
                j += 2 if code[j] == '\\' else 1
            j += 1
            out.append(code[i:j])
            i = j
            continue

        out.append(c)
        i += 1

    return ''.join(out)


def is_node(x):
    return (not isinstance(x, enum.Enum)
            and type(x).__module__.startswith("luaparser")
            and hasattr(x, "__dict__"))


def fields(node):
    return [k for k in vars(node) if not k.startswith("_") and k != "parent"]


def iter_blocks(node, seen=None):
    """Все Block в дереве, включая вложенные."""
    if seen is None:
        seen = set()
    if id(node) in seen:
        return
    seen.add(id(node))
    if isinstance(node, astnodes.Block):
        yield node
    if isinstance(node, list):
        children = node
    elif is_node(node):
        children = [getattr(node, k) for k in fields(node)]
    else:
        return
    for child in children:
        if isinstance(child, list) or is_node(child):
            yield from iter_blocks(child, seen)


def arg_names(args):
    return {a.id for a in args if isinstance(a, astnodes.Name)}


def declared_names(stmt):
    if isinstance(stmt, astnodes.LocalAssign):
        return [t.id for t in stmt.targets if isinstance(t, astnodes.Name)]
    if isinstance(stmt, astnodes.LocalFunction):
        return [stmt.name.id]
    return []


def make_ref(name):
    # Явно DOT, чтобы печаталось _L.name, а не _L[name]
    return astnodes.Index(idx=astnodes.Name(name),
                          value=astnodes.Name(TABLE),
                          notation=astnodes.IndexNotation.DOT)


def rw(node, live, shadow):
    """
    Переписывает обращения к перенесённым переменным (live).
    shadow — имена, перекрытые вложенным local / параметром / переменной цикла.
    """
    if isinstance(node, list):
        return [rw(n, live, shadow) for n in node]
    if not is_node(node):
        return node

    if isinstance(node, astnodes.Name):
        if node.id in live and node.id not in shadow:
            return make_ref(node.id)
        return node

    if isinstance(node, astnodes.Block):
        sh = set(shadow)
        out = []
        for stmt in node.body:
            if isinstance(stmt, astnodes.LocalAssign):
                stmt.values = rw(stmt.values, live, sh)  # справа — до объявления
                sh.update(declared_names(stmt))
                out.append(stmt)
            else:
                if isinstance(stmt, astnodes.LocalFunction):
                    sh.add(stmt.name.id)
                out.append(rw(stmt, live, sh))
        node.body = out
        return node

    if isinstance(node, astnodes.LocalFunction):
        inner = shadow | {node.name.id} | arg_names(node.args)
        node.body = rw(node.body, live, inner)
        return node

    if isinstance(node, (astnodes.Function, astnodes.AnonymousFunction)):
        if isinstance(node, astnodes.Function) and isinstance(node.name, astnodes.Name):
            if node.name.id in live and node.name.id not in shadow:
                node.name = make_ref(node.name.id)
        node.body = rw(node.body, live, shadow | arg_names(node.args))
        return node

    tname = type(node).__name__
    if tname in ("NumericFor", "GenericFor"):
        loop_vars = set()
        for attr in ("target", "targets"):
            v = getattr(node, attr, None)
            for t in (v if isinstance(v, list) else [v]):
                if isinstance(t, astnodes.Name):
                    loop_vars.add(t.id)
        inner = shadow | loop_vars
        for key in fields(node):
            if key in ("target", "targets"):
                continue
            sh = inner if key == "body" else shadow
            setattr(node, key, rw(getattr(node, key), live, sh))
        return node

    if tname in ("Label", "Goto"):
        return node

    if isinstance(node, astnodes.Index):
        node.value = rw(node.value, live, shadow)
        if node.notation == astnodes.IndexNotation.SQUARE:
            node.idx = rw(node.idx, live, shadow)
        return node

    if isinstance(node, astnodes.Invoke):
        node.source = rw(node.source, live, shadow)
        if not isinstance(node.func, astnodes.Name):  # имя метода не трогаем
            node.func = rw(node.func, live, shadow)
        node.args = rw(node.args, live, shadow)
        return node

    if isinstance(node, astnodes.Field):
        if getattr(node, "between_brackets", False):  # {[k] = v}: ключ — выражение
            node.key = rw(node.key, live, shadow)
        node.value = rw(node.value, live, shadow)
        return node

    for key in fields(node):
        setattr(node, key, rw(getattr(node, key), live, shadow))
    return node


def main():
    with open(SRC, "r", encoding="utf-8") as f:
        code = f.read()

    code = strip_comments(code)
    tree = ast.parse(code)

    # 1. Самый тяжёлый блок (включая вложенные)
    target, max_locals = None, 0
    for blk in iter_blocks(tree):
        cnt = 0
        for s in blk.body:
            if isinstance(s, astnodes.LocalAssign):
                cnt += len(s.targets)
            elif isinstance(s, astnodes.LocalFunction):
                cnt += 1
        if cnt > max_locals:
            target, max_locals = blk, cnt

    print(f"Найдено локалок в самом тяжелом блоке: {max_locals}")
    if target is None or max_locals <= LIMIT:
        print(f"Локалок <= {LIMIT}. Перенос не требуется.")
        return

    # 2. Имена, уходящие в таблицу (с 151-й по порядку объявления)
    all_names = []
    for s in target.body:
        all_names += declared_names(s)
    overflow = set(all_names[LIMIT:])
    print(f"Переносим в {TABLE}: {len(overflow)} переменных")

    # 3. Перестройка тела блока
    out = [astnodes.LocalAssign(targets=[astnodes.Name(TABLE)],
                                values=[astnodes.Table([])])]
    live = set()  # перенесённые имена, уже объявленные выше по тексту

    for s in target.body:
        if isinstance(s, astnodes.LocalAssign):
            is_moved = lambda t: isinstance(t, astnodes.Name) and t.id in overflow
            moved = [t for t in s.targets if is_moved(t)]
            kept = [t for t in s.targets if not is_moved(t)]
            values = rw(s.values, live, set())

            if not moved:
                s.values = values
                out.append(s)
            else:
                if kept:
                    # Ограничение: если справа есть то же имя, что и у kept-переменной,
                    # оно увидит nil. Такие случаи переименуйте вручную.
                    out.append(astnodes.LocalAssign(targets=kept, values=[]))
                if values:
                    targets = [make_ref(t.id) if is_moved(t) else t for t in s.targets]
                    out.append(astnodes.Assign(targets=targets, values=values))
                live.update(t.id for t in moved)

        elif isinstance(s, astnodes.LocalFunction):
            if s.name.id in overflow:
                live.add(s.name.id)  # до rw, чтобы рекурсия работала
                body = rw(s.body, live, arg_names(s.args))
                out.append(astnodes.Function(name=make_ref(s.name.id),
                                             args=s.args, body=body))
            else:
                out.append(rw(s, live, set()))

        else:
            out.append(rw(s, live, set()))

    target.body = out

    # 4. Сохранение
    result = ast.to_lua_source(tree)
    with open(DST, "w", encoding="utf-8") as f:
        f.write(result)
    print(f"Готово! Сохранено в {DST}")


if __name__ == "__main__":
    main()
