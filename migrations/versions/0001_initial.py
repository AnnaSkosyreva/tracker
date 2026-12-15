"""Начальная схема: пользователи с анонимным токеном, категории, операции, лимиты.

Revision ID: 0001_initial
Revises:
Create Date: 2026-12-15
"""
from alembic import op
import sqlalchemy as sa

revision = "0001_initial"
down_revision = None
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "users",
        sa.Column("id", sa.Text(), primary_key=True),
        sa.Column("token", sa.Text(), nullable=False, unique=True),
        sa.Column("phone", sa.Text(), nullable=True),
        sa.Column("created_at", sa.TIMESTAMP(timezone=True), nullable=False,
                  server_default=sa.text("now()")),
    )

    op.create_table(
        "categories",
        sa.Column("id", sa.Text(), primary_key=True),
        sa.Column("user_id", sa.Text(), sa.ForeignKey("users.id"), nullable=False),
        sa.Column("name", sa.Text(), nullable=False),
        sa.Column("kind", sa.Text(), nullable=False),
        sa.Column("is_default", sa.Integer(), nullable=False, server_default=sa.text("0")),
        sa.Column("created_at", sa.TIMESTAMP(timezone=True), nullable=False,
                  server_default=sa.text("now()")),
        sa.CheckConstraint("length(name) <= 40", name="ck_categories_name_len"),
        sa.CheckConstraint("kind IN ('income', 'expense')", name="ck_categories_kind"),
    )
    op.create_index("idx_categories_user", "categories", ["user_id", "kind"])

    op.create_table(
        "transactions",
        sa.Column("id", sa.Text(), primary_key=True),
        sa.Column("user_id", sa.Text(), sa.ForeignKey("users.id"), nullable=False),
        sa.Column("type", sa.Text(), nullable=False),
        sa.Column("amount", sa.Integer(), nullable=False),
        sa.Column("date", sa.Text(), nullable=False),
        sa.Column("category_id", sa.Text(), sa.ForeignKey("categories.id"), nullable=False),
        sa.Column("note", sa.Text(), nullable=False, server_default=sa.text("''")),
        sa.Column("created_at", sa.TIMESTAMP(timezone=True), nullable=False,
                  server_default=sa.text("now()")),
        sa.Column("updated_at", sa.TIMESTAMP(timezone=True), nullable=False,
                  server_default=sa.text("now()")),
        sa.CheckConstraint("type IN ('income', 'expense')", name="ck_transactions_type"),
        sa.CheckConstraint("amount > 0", name="ck_transactions_amount"),
        sa.CheckConstraint("length(note) <= 200", name="ck_transactions_note_len"),
    )
    op.create_index("idx_tx_user_date", "transactions", ["user_id", "date"])
    op.create_index("idx_tx_category", "transactions", ["category_id"])

    op.create_table(
        "budgets",
        sa.Column("id", sa.Text(), primary_key=True),
        sa.Column("user_id", sa.Text(), sa.ForeignKey("users.id"), nullable=False),
        sa.Column("month", sa.Text(), nullable=False),
        sa.Column("category_id", sa.Text(), sa.ForeignKey("categories.id"), nullable=False),
        sa.Column("limit_amount", sa.Integer(), nullable=False),
        sa.UniqueConstraint("user_id", "month", "category_id", name="uq_budgets_user_month_category"),
        sa.CheckConstraint("length(month) = 7", name="ck_budgets_month_len"),
        sa.CheckConstraint("limit_amount >= 0", name="ck_budgets_limit_nonneg"),
    )
    op.create_index("idx_budgets_user_month", "budgets", ["user_id", "month"])


def downgrade() -> None:
    op.drop_table("budgets")
    op.drop_table("transactions")
    op.drop_table("categories")
    op.drop_table("users")
