"""儲值訂單的收款目標快照（側表）與舊版待付款訂單安全遷移工具。"""

from sqlalchemy import ForeignKey, Integer, String, func, select
from sqlalchemy.ext.asyncio import async_sessionmaker
from sqlalchemy.orm import Mapped, mapped_column

from app.config import ADDRESS_RE, TokenConfig
from app.db import Base
from app.models import DepositOrder


class DepositOrderTarget(Base):
    """儲值訂單建立當下的收款目標快照。

    與 deposit_orders 分開建表（一對一，以 order_id 為主鍵）：
    設定檔日後更改收款地址、合約或精度時，歷史訂單仍保留並掃描當時的收款目標，不會靜默切換。
    """

    __tablename__ = "deposit_order_targets"

    order_id: Mapped[int] = mapped_column(ForeignKey("deposit_orders.id"), primary_key=True)
    chain: Mapped[str] = mapped_column(String(32), index=True)
    to_address: Mapped[str] = mapped_column(String(42))
    token: Mapped[str] = mapped_column(String(16))
    token_contract: Mapped[str] = mapped_column(String(42))
    decimals: Mapped[int] = mapped_column(Integer)


async def count_legacy_pending_orders(session, chain: str) -> int:
    """統計指定鏈上「尚未建立收款目標快照」的待付款訂單數量。"""
    return (
        await session.execute(
            select(func.count())
            .select_from(DepositOrder)
            .outerjoin(DepositOrderTarget, DepositOrderTarget.order_id == DepositOrder.id)
            .where(
                DepositOrder.chain == chain,
                DepositOrder.status == "pending",
                DepositOrderTarget.order_id.is_(None),
            )
        )
    ).scalar_one()


async def pending_targets_for_chain(session, chain: str) -> list[DepositOrderTarget]:
    """取得指定鏈上所有待付款訂單的目標快照。"""
    return (
        await session.execute(
            select(DepositOrderTarget)
            .join(DepositOrder, DepositOrder.id == DepositOrderTarget.order_id)
            .where(
                DepositOrder.chain == chain,
                DepositOrder.status == "pending",
                DepositOrderTarget.chain == chain,
            )
        )
    ).scalars().all()


async def migrate_legacy_pending_orders(
    sm: async_sessionmaker,
    *,
    chain: str,
    receive_address: str,
    tokens: dict[str, TokenConfig],
) -> int:
    """明確且安全地幫舊版待付款訂單補寫收款目標快照。

    必須由站長／維護指令明確提供「建立那些舊訂單時實際使用的」收款地址與代幣設定；
    若有任一待付款舊單的幣種不在提供的代幣設定中，整批失敗回滾，絕不猜測或靜默切換。
    """
    if not ADDRESS_RE.match(receive_address):
        raise ValueError(f"receive_address 格式錯誤：{receive_address}")
    normalized_addr = receive_address.lower()
    tokens_by_symbol = {symbol.upper(): cfg for symbol, cfg in tokens.items()}

    async with sm.begin() as session:
        legacy_orders = (
            await session.execute(
                select(DepositOrder)
                .outerjoin(DepositOrderTarget, DepositOrderTarget.order_id == DepositOrder.id)
                .where(
                    DepositOrder.chain == chain,
                    DepositOrder.status == "pending",
                    DepositOrderTarget.order_id.is_(None),
                )
            )
        ).scalars().all()
        for order in legacy_orders:
            token_cfg = tokens_by_symbol.get(order.token.upper())
            if token_cfg is None:
                raise ValueError(
                    f"遷移失敗：舊訂單 #{order.id} 的幣種 {order.token} 不在提供的代幣設定中"
                )
            session.add(
                DepositOrderTarget(
                    order_id=order.id,
                    chain=order.chain,
                    to_address=normalized_addr,
                    token=order.token,
                    token_contract=token_cfg.contract.lower(),
                    decimals=token_cfg.decimals,
                )
            )
        return len(legacy_orders)
