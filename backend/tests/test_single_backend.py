import pytest

from app import main


async def test_a_second_backend_cannot_claim_the_executor(db):
    first = await main.claim_executor()
    try:
        with pytest.raises(RuntimeError, match="already running"):
            await main.claim_executor()
    finally:
        await first.close()
    second = await main.claim_executor()
    await second.close()
