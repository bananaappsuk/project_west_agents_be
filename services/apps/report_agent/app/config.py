from platform_common.config import BaseServiceSettings


class Settings(BaseServiceSettings):
    service_name: str = "report_agent"
    app_key: str = "report-agent"  # token audience this service accepts

    # ── What this agent is ──────────────────────────────────────────────────
    #
    # One agent with two role-based capabilities, which is how the Project West
    # architecture draws it:
    #
    #   * supervisor drafting      -- ingest, draft, flag, revise
    #   * coordinator QA and       -- check, flag, verify, monitor
    #     distribution
    #
    # Two capabilities rather than two services, because they share the report
    # record, the document store and the source material, and splitting them
    # would mean two deployments agreeing about all three.
    #
    # Only the drafting half is built. The QA half needs the Reports mailbox
    # permissions that do not exist yet (no Mail.Read assignment exists in the
    # tenant at all), so building it now would mean building against a
    # contract nobody has agreed. `coordinator_qa_enabled` is the switch it
    # will arrive behind, and it is off and does nothing yet -- named here so
    # the shape of what is missing is visible rather than implied.
    coordinator_qa_enabled: bool = False

    # No `cron_enabled` here, unlike the mail and voice agents, and that is
    # deliberate rather than an omission.
    #
    # Those two poll a mailbox and a phone system: work arrives whether or not
    # anybody asked for it, so they need a scheduler and a switch to stop it.
    # Drafting is not like that. A draft is produced because somebody asked
    # for one -- the request carries the observations, which is what keeps this
    # service from needing to read case records for itself -- so there is
    # nothing for a scheduler to sweep up.
    #
    # The first version of this file carried `cron_enabled` copied from its
    # neighbours, with no scheduler behind it. The voice agent's own config
    # says why that is worse than nothing: "configuration that looks like a
    # control but is not is worse than none." If a sweep is ever wanted -- for
    # drafts that were produced and never accepted by the CRM, which is the
    # one case -- it arrives with a scheduler, and the switch arrives with it.

    # ── CRM ─────────────────────────────────────────────────────────────────
    #
    # Off by default so an environment without real CRM credentials never
    # calls out. The agent reaches exactly one CRM endpoint,
    # `/intake/report-draft`, plus `/intake/attachment` to upload the document
    # first -- and that is the whole of its write surface by design.
    # Architecture row 13: AI does not write CRM business tables.
    # ── The CRM asking for a draft ──────────────────────────────────────────
    #
    # `POST /reports/drafts` is behind a bearer token this service validates
    # against the platform auth service. The CRM holds no credential there --
    # it authenticates its own users with Entra and has never had a token for
    # this audience -- so without a second door a supervisor filling in the
    # observation form had no way to reach this service at all. That one
    # missing hop is what stopped the flow being continuous: the drafting pass
    # had to be started by hand, outside the application.
    #
    # So a server-to-server door with a shared secret, exactly as the voice
    # agent's `/crm-callback` already does it. Unset refuses everything rather
    # than waving callers through: this endpoint spends model budget and writes
    # a document into the CRM, so an unconfigured deployment must fail closed.
    crm_request_secret: str = ""

    crm_enabled: bool = False
    crm_base_url: str = "http://localhost:8000/api/v1"
    crm_client_id: str = ""
    crm_api_key: str = ""

    # ── Drafting ────────────────────────────────────────────────────────────
    #
    # The model that turns a supervisor's observations into report prose.
    #
    # Unset means **no model**, and the agent then drafts structurally: it
    # lays the observations out under the report's own headings, flags what is
    # missing, and writes no prose of its own. That is a deliberate and
    # useful mode rather than a degraded one -- it is the mode in which every
    # word in the document came from the supervisor, which is the strongest
    # thing a draft can say about itself. It is also what runs in CI.
    drafting_model_api_key: str | None = None
    drafting_model: str = "claude-sonnet-5-5"
    #: Hard ceiling on a single drafting call, so a runaway prompt cannot
    #: become a runaway bill.
    drafting_max_output_tokens: int = 4000

    # Minimum words of observation before drafting is worth attempting. Below
    # this the agent flags the gap and drafts the skeleton rather than
    # inventing a narrative out of one sentence, which is the failure mode
    # that would put invented detail in front of a court.
    drafting_minimum_words: int = 40

    # ── Filling the report from a supervisor's notes ────────────────────────
    #
    # The notes are sorted into the report's boxes by the agent factory's
    # `report-agent.notes` agent, which holds the model key -- the same route
    # the mail and voice agents take, so there is one model key in one place.
    # The answer is returned to the CRM as a suggestion and is not stored here.
    agent_factory_url: str = "http://localhost:8002"
    agent_factory_internal_key: str | None = None


settings = Settings()
