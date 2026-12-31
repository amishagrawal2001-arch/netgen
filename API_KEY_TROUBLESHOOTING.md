# The API key of a cloud AI

Netgen AI needs no key: the AI of the netgen server answers when it is installed (client: Install → Install Netgen AI…). This is about the other way, a cloud AI with the interface of OpenAI.

## Set it

In the client: Tools → Netgen AI → Settings. Choose who answers, the service and the key, and press Save. The key goes to every server in your list, because the server asks the cloud AI, not your computer. The window says when a server could not use it.

Or over the API:

```bash
curl -X POST http://<server>:5050/api/ai/settings -H "Content-Type: application/json" \
     -d '{"openai_api_key": "<key>", "openai_api_base": "https://api.groq.com/openai/v1"}'
```

Leave `openai_api_base` out for OpenAI. Azure OpenAI, OpenRouter, Groq and programs on the server itself (localhost) are accepted, other addresses are refused, so that nobody can send the key somewhere else.

## Look what is wrong

```bash
curl "http://<server>:5050/api/ai/status?ai_mode_preference=cloud"
```

| It says | What helps |
|---|---|
| "A cloud AI is chosen, but there is no API key yet." | Save the key in the settings of the client again. |
| `cloud.models` is empty | The key is wrong, or the server has no way to the internet. Test it on the server: `curl https://api.openai.com/v1/models -H "Authorization: Bearer <key>"` |
| The answer says that the model is not there | Choose another one in the settings, or "Choose for me". |

The server keeps the key in `/opt/OSTG/.ostg_ai_server_settings.env`, which only root can read, so it is still there after a restart. `OPENAI_API_KEY` in the environment of the server works too. To remove the key, empty the field in the settings and press Save.
