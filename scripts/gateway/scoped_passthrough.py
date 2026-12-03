"""Keep local tokenizer/score pass-through requests scoped to the caller's model (local/CI hook).

The pinned gateway skips its model allowlist on custom routes, so the virtual-key contract is reapplied here.
"""
from fastapi import HTTPException
from litellm.integrations.custom_logger import CustomLogger


class ScopedPassThrough(CustomLogger):
    async def async_pre_call_hook(self, user_api_key_dict, cache, data, call_type):
        if call_type == "pass_through_endpoint":
            model = data.get("model")
            allowed = user_api_key_dict.models or []
            if not isinstance(model, str) or not model or model not in allowed:
                raise HTTPException(status_code=403, detail="model access denied")
        return data


guard = ScopedPassThrough()
