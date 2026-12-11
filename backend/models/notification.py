from sqlalchemy import Column, Integer, String, Boolean, DateTime, ForeignKey
from sqlalchemy.sql import func
from backend.database import Base

class Notification(Base):
    __tablename__ = "notifications"
    id         = Column(Integer, primary_key=True, index=True)
    user_id    = Column(Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    title      = Column(String, nullable=False)
    body       = Column(String, nullable=True)
    is_read    = Column(Boolean, default=False, nullable=False)
    # Wohin Antippen in der Liste führt (z. B. /chat/12); alte Einträge haben keins
    url        = Column(String, nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now())
