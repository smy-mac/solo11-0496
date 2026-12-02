"""物料份额与双边实物分录。"""
from .store import integer, require, text

PENDING = '站端隔离待转位'
RECOVERY = '人工回收'


def holdings(ctx, column, value):
    assert column in ('batch', 'cycle', 'place')
    return [dict(row) for row in ctx.db.execute(
        f'SELECT * FROM holdings WHERE {column}=? AND grams>0 ORDER BY id', (value,))]


def share(ctx, key):
    text(key, '份额')
    row = ctx.db.execute('SELECT * FROM holdings WHERE id=?', (key,)).fetchone()
    require(row is not None and row['grams'] > 0, '份额已耗尽或未知')
    return dict(row)


def used(ctx, place):
    return ctx.db.execute('SELECT coalesce(sum(liters),0) FROM holdings WHERE place=?', (place,)).fetchone()[0]


def entry(ctx, batch, key, place, grams, liters):
    ctx.db.execute('INSERT INTO movements(event,batch,share,place,grams,liters) VALUES (?,?,?,?,?,?)',
                   (ctx.id, batch, key, place, grams, liters))


def add(ctx, key, batch, place, grams, liters, state='正常', cycle=None, scope=None, parent=None):
    text(key, '新份额')
    require(ctx.db.execute('SELECT 1 FROM holdings WHERE id=?', (key,)).fetchone() is None, '份额身份已使用')
    ctx.db.execute('INSERT INTO holdings VALUES (?,?,?,?,?,?,?,?,?,?,?)',
                   (key, batch, place, grams, liters, state, cycle, scope, parent, None, ctx.id))
    entry(ctx, batch, key, place, grams, liters)


def transfer(ctx, source, place, *, key, grams, liters, received_liters,
             state=None, cycle=None, scope=None):
    integer(grams, '实测克数', 1)
    integer(liters, '来源升数')
    integer(received_liters, '目的升数')
    require(grams <= source['grams'] and liters <= source['liters'], '上游份额余额不足')
    require(grams < source['grams'] or liters == source['liters'], '整份迁移必须结清来源容积')
    ctx.db.execute('UPDATE holdings SET grams=grams-?,liters=liters-?,evidence=? WHERE id=?',
                   (grams, liters, ctx.id, source['id']))
    entry(ctx, source['batch'], source['id'], source['place'], -grams, -liters)
    add(ctx, key, source['batch'], place, grams, received_liters, state or source['state'],
        cycle, scope or source['scope'], source['id'])
    return {'share': key, 'batch': source['batch'], 'from': source['place'], 'to': place,
            'grams': grams, 'source_liters': liters, 'liters': received_liters}


def measured(ctx, source, place, **options):
    require(ctx.data['batch'] == source['batch'], '父批次不匹配')
    return transfer(ctx, source, place, key=ctx.data['output'], grams=ctx.data['grams'],
                    liters=ctx.data['source_liters'], received_liters=ctx.data['liters'], **options)


def mark(ctx, source, state, scope):
    ctx.db.execute('UPDATE holdings SET state=?,scope=?,compact=NULL,evidence=? WHERE id=?',
                   (state, scope, ctx.id, source['id']))


def revolume(ctx, source, liters, compact):
    ctx.db.execute('UPDATE holdings SET liters=?,compact=?,evidence=? WHERE id=?',
                   (liters, compact, ctx.id, source['id']))
    entry(ctx, source['batch'], source['id'], source['place'], 0, liters - source['liters'])
