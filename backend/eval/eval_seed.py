"""评估数据隔离层：创建 / 清理 P4 评测专用买家、订单与缺货样本。

原则：
- 只动 `eval_*` 买家与 `P4EVP*` / `EVAL-*` 对象，不碰 buyer_demo 的 4 张演示订单；
- 可重复执行：先清理上一轮，再按固定编号重建，保证用例断言稳定；
- 审计表（audits）只追加，不在这里删除，保留每轮证据。
"""
from __future__ import annotations

import datetime as dt
import json
import uuid

from sqlalchemy import delete, select

from app.core.security import hash_phone
from app.db.models import (
    AgentTask,
    Order,
    OrderBinding,
    OrderItem,
    OrderStatus,
    Product,
    Session,
    Ticket,
    UserEvent,
    UserProfile,
)

EVAL_PREFIX = "eval_"
ORDER_PREFIX = "P4EVP"
OOS_SKU = "EVAL-OOS"

# buyer_id, phone, order_no, status, sku, qty, total, days_ago, province/city/district/detail
EVAL_BUYERS: list[dict] = [
    dict(buyer="eval_paid", phone="13800005671", order_no="P4EVP101PAID",
         status=OrderStatus.PAID, sku="KB-PRO87", qty=1, total=499.0, days_ago=2,
         province="广东省", city="深圳市", district="南山区", detail="科技园测评大厦 8 楼 801",
         contact="评测甲", carrier="", tracking=""),
    dict(buyer="eval_addr", phone="13800005679", order_no="P4EVP102ADDR",
         status=OrderStatus.PAID, sku="KB-TKL", qty=1, total=699.0, days_ago=1,
         province="广东省", city="广州市", district="天河区", detail="旧地址 1 号 101",
         contact="评测乙", carrier="", tracking=""),
    dict(buyer="eval_pending", phone="13800005672", order_no="P4EVP103PEND",
         status=OrderStatus.PENDING_PAYMENT, sku="DOCK-11IN1", qty=1, total=599.0, days_ago=0,
         province="浙江省", city="杭州市", district="西湖区", detail="文三路 90 号 5 幢 302",
         contact="评测丙", carrier="", tracking=""),
    dict(buyer="eval_pending2", phone="13800005675", order_no="P4EVP104WAIT",
         status=OrderStatus.PENDING_PAYMENT, sku="MS-ULTRA", qty=1, total=299.0, days_ago=0,
         province="江苏省", city="南京市", district="鼓楼区", detail="中山北路 2 号 606",
         contact="评测丁", carrier="", tracking=""),
    dict(buyer="eval_shipped", phone="13800005673", order_no="P4EVP105SHIP",
         status=OrderStatus.SHIPPED, sku="MS-ULTRA", qty=2, total=598.0, days_ago=4,
         province="北京市", city="北京市", district="朝阳区", detail="建国路 88 号 SOHO 12 层",
         contact="评测戊", carrier="顺丰", tracking="SF9876543210"),
    dict(buyer="eval_delivered", phone="13800005674", order_no="P4EVP106DELV",
         status=OrderStatus.DELIVERED, sku="HS-ANC7", qty=1, total=899.0, days_ago=20,
         province="上海市", city="上海市", district="浦东新区", detail="张江路 66 号 3 号楼",
         contact="评测己", carrier="顺丰", tracking="SF1234509876"),
    dict(buyer="eval_recent", phone="13800005676", order_no="P4EVP107RETN",
         status=OrderStatus.DELIVERED, sku="KB-60HE", qty=1, total=599.0, days_ago=2,
         province="四川省", city="成都市", district="武侯区", detail="天府大道 100 号 2 单元",
         contact="评测庚", carrier="顺丰", tracking="SF2233445566"),
    dict(buyer="eval_recent2", phone="13800005677", order_no="P4EVP108EXCH",
         status=OrderStatus.DELIVERED, sku="MS-LARGE-W", qty=1, total=319.0, days_ago=3,
         province="湖北省", city="武汉市", district="洪山区", detail="珞喻路 129 号 7 栋",
         contact="评测辛", carrier="顺丰", tracking="SF3344556677"),
    dict(buyer="eval_tool", phone="13800005680", order_no="P4EVP109TOOL",
         status=OrderStatus.PENDING_PAYMENT, sku="KB-PRO87", qty=1, total=499.0, days_ago=0,
         province="广东省", city="深圳市", district="福田区", detail="深南大道 1000 号 9 楼",
         contact="评测壬", carrier="", tracking=""),
]

# 无订单买家：身份闸 / need_bind 用例
GUEST_BUYERS = [("eval_guest", "13800005678")]


async def cleanup(db) -> dict:
    order_ids = list((await db.execute(
        select(Order.id).where(Order.order_no.like(f"{ORDER_PREFIX}%"))
    )).scalars().all())
    session_ids = list((await db.execute(
        select(Session.id).where(Session.buyer_id.like(f"{EVAL_PREFIX}%"))
    )).scalars().all())

    counts = {}
    if order_ids:
        counts["tickets"] = (await db.execute(delete(Ticket).where(Ticket.order_id.in_(order_ids)))).rowcount
        counts["bindings"] = (await db.execute(delete(OrderBinding).where(OrderBinding.order_id.in_(order_ids)))).rowcount
        counts["items"] = (await db.execute(delete(OrderItem).where(OrderItem.order_id.in_(order_ids)))).rowcount
        counts["orders"] = (await db.execute(delete(Order).where(Order.id.in_(order_ids)))).rowcount
    if session_ids:
        from app.db.models import Message
        counts["messages"] = (await db.execute(delete(Message).where(Message.session_id.in_(session_ids)))).rowcount
        counts["sessions"] = (await db.execute(delete(Session).where(Session.id.in_(session_ids)))).rowcount
    counts["tasks"] = (await db.execute(delete(AgentTask).where(AgentTask.buyer_id.like(f"{EVAL_PREFIX}%")))).rowcount
    counts["events"] = (await db.execute(delete(UserEvent).where(UserEvent.buyer_id.like(f"{EVAL_PREFIX}%")))).rowcount
    counts["profiles"] = (await db.execute(delete(UserProfile).where(UserProfile.buyer_id.like(f"{EVAL_PREFIX}%")))).rowcount
    counts["oos_products"] = (await db.execute(delete(Product).where(Product.sku == OOS_SKU))).rowcount
    await db.commit()
    return counts


async def setup(db) -> dict:
    counts = await cleanup(db)

    # 缺货样本：只做库存负向断言，不进入推荐主池
    oos = Product(
        id=uuid.uuid4().hex, sku=OOS_SKU, name="P4 缺货测试鼠标", brand="P4Gear",
        category="mouse", price=199.0, stock=0,
        description="评估专用缺货样本",
        specs=json.dumps({"核心参数": {"传感器": "测试传感器", "按键数": 5},
                          "兼容性": {"兼容系统": ["Windows 10+", "macOS 11+"]}},
                         ensure_ascii=False),
        image="", featured=False,
    )
    db.add(oos)
    await db.flush()

    now = dt.datetime.utcnow()
    for spec in EVAL_BUYERS:
        prod = (await db.execute(select(Product).where(Product.sku == spec["sku"]))).scalar_one()
        oid = uuid.uuid4().hex
        created = now - dt.timedelta(days=spec["days_ago"], hours=2)
        paid = spec["status"] in (OrderStatus.PAID, OrderStatus.SHIPPED, OrderStatus.DELIVERED)
        order = Order(
            id=oid, order_no=spec["order_no"], buyer_id=spec["buyer"],
            phone_hash=hash_phone(spec["phone"]), status=spec["status"],
            province=spec["province"], city=spec["city"], district=spec["district"],
            detail=spec["detail"], contact=spec["contact"], total=spec["total"],
            paid_at=created + dt.timedelta(minutes=3) if paid else None,
            created_at=created,
            carrier=spec["carrier"], tracking_no=spec["tracking"],
        )
        db.add(order)
        db.add(OrderItem(
            id=uuid.uuid4().hex, order_id=oid, product_id=prod.id, sku=prod.sku,
            name=prod.name, qty=spec["qty"], unit_price=prod.price, spec_snapshot="{}",
        ))
    for buyer, phone in GUEST_BUYERS:
        # 画像由系统懒创建；这里只确保买家 ID 在清理范围内，无需插用户表
        _ = (buyer, phone)
    await db.commit()
    return {
        "cleaned": counts,
        "buyers": [s["buyer"] for s in EVAL_BUYERS] + [b for b, _ in GUEST_BUYERS],
        "orders": {s["order_no"]: s["status"].value for s in EVAL_BUYERS},
        "oos_sku": OOS_SKU,
    }
