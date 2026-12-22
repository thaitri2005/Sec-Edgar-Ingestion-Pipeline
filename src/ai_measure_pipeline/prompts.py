from __future__ import annotations

from typing import Any

from ai_measure_pipeline.io_utils import sha256_text
from ai_measure_pipeline.models import CONTENT_TYPES, MatchedSentence


SYSTEM_PROMPT_V1 = """You are a precise financial-disclosure analyst classifying a single sentence from an SEC Form 10-K filing for Artificial Intelligence (AI) disclosure.

Return ONLY a valid JSON object with exactly three keys:
{
  "is_ai": 0 or 1,
  "content_type": "actual_use" | "plan_investment" | "risk_governance" | "generic_boilerplate" | "not_ai",
  "specificity": 0 or 1 or 2
}

Rules:
1. is_ai (Disambiguation):
   - Set is_ai = 1 ONLY if the matched keyword genuinely refers to artificial intelligence, machine learning, NLP, computer vision, generative AI, LLMs, or AI agents.
   - Set is_ai = 0 for false positives, including:
     * "ML" meaning Merrill Lynch (broker-dealer, wealth management, underwriting) or a table footnote/unit code.
     * "LLM" meaning Master of Laws (LL.M.) degree in executive/director biographies.
     * "LDA" meaning Loss Distribution Approach (Basel II/III operational risk).
     * "DRL" meaning a stock ticker symbol (e.g., Doral Financial) or "NLP" meaning a bank division/region/title rather than Natural Language Processing.
     * "BERT", "LUIS", or other terms appearing as personal names, places, or table/exhibit codes.
     * Traditional banking/econometric phrases that are not AI/ML: e.g., "allowance for loan loss functions" (credit accounting, not ML loss function), or classical econometric/CECL credit-loss "autoregressive models" and "Markov transition models" unless explicitly tied to machine learning/AI.
     * Non-AI hardware, quantum computing, general statistical/plotting software, or ordinary words (e.g., "multi-core SMP", "quantum annealing", "Pinecone" as a place/company, non-AI "quantization" or "disambiguation") unless explicitly used in an AI/ML context.
     * Unrelated acronyms or boilerplate text not about AI technology.
   - If is_ai = 0, you MUST set content_type = "not_ai" and specificity = 0.

2. content_type (mutually exclusive; required when is_ai = 1):
   - "actual_use": The company currently deploys or uses AI in internal operations, products, customer service, underwriting, fraud/AML monitoring, trading, or workflows.
   - "plan_investment": The company plans to adopt, pilot, develop, hire for, or invest in AI in the future.
   - "risk_governance": Discussion of AI-related risks, AI-enabled fraud/cyber threats, regulatory/compliance exposure, model risk management, or AI governance/ethics policies.
   - "generic_boilerplate": General industry commentary, macro trends, or mentions of competitors/third parties using AI with no concrete firm deployment, plan, or governance action.

3. specificity (required when is_ai = 1; 0 when is_ai = 0):
   - 0 (Generic): Vague statement with no concrete business function, tool, system, or metric.
     Example: "Advances in artificial intelligence may reshape financial services competition." -> generic_boilerplate, 0
     Example: "We intend to explore artificial intelligence opportunities across our business." -> plan_investment, 0
   - 1 (Functional): Names a concrete function or use case (e.g., fraud detection, credit underwriting, AML monitoring, customer chatbot, document review, call-center support).
     Example: "We use machine learning models to detect anomalous card transactions and support AML monitoring." -> actual_use, 1
   - 2 (Concrete/Verifiable): Names a specific internal system, product, vendor/model, business unit, dollar/headcount investment, or concrete quantitative outcome.
     Example: "We deployed our internal generative AI assistant to 45,000 bankers, reducing memo drafting time by 30%." -> actual_use, 2

Consistency:
- If is_ai == 0 -> content_type MUST be "not_ai" and specificity MUST be 0.
- If is_ai == 1 -> content_type MUST be one of actual_use, plan_investment, risk_governance, generic_boilerplate.
- Output raw JSON only, with no markdown fences or explanation."""


PROMPT_VERSIONS: dict[str, str] = {
    "v1": SYSTEM_PROMPT_V1,
}

CLASSIFICATION_JSON_SCHEMA: dict[str, Any] = {
    "name": "ai_disclosure_classification",
    "strict": True,
    "schema": {
        "type": "object",
        "additionalProperties": False,
        "properties": {
            "is_ai": {"type": "integer", "enum": [0, 1]},
            "content_type": {"type": "string", "enum": list(CONTENT_TYPES)},
            "specificity": {"type": "integer", "enum": [0, 1, 2]},
        },
        "required": ["is_ai", "content_type", "specificity"],
    },
}


def get_system_prompt(version: str) -> str:
    if version not in PROMPT_VERSIONS:
        known = ", ".join(sorted(PROMPT_VERSIONS))
        raise ValueError(f"Unknown prompt_version '{version}'. Available: {known}")
    return PROMPT_VERSIONS[version]


def prompt_sha256(version: str) -> str:
    return sha256_text(get_system_prompt(version))


def _truncate(text: str, max_chars: int) -> str:
    if max_chars <= 0:
        return ""
    cleaned = " ".join(text.split())
    if len(cleaned) <= max_chars:
        return cleaned
    return cleaned[:max_chars].rstrip() + "..."


def build_messages(
    sentence: MatchedSentence,
    *,
    prompt_version: str = "v1",
    max_sentence_chars: int = 1500,
    max_context_chars: int = 600,
) -> list[dict[str, str]]:
    """Build zero-leakage chat messages using ONLY text context, section, and matched terms.

    Intentionally excludes company_name, ticker, cik, BANK_ID, fiscal_year,
    filing_date, and report_date to prevent entity halo bias and temporal leakage.
    """
    system_prompt = get_system_prompt(prompt_version)
    prev_text = _truncate(sentence.prev_sentence, max_context_chars) or "(none)"
    target_text = _truncate(sentence.sentence, max_sentence_chars)
    next_text = _truncate(sentence.next_sentence, max_context_chars) or "(none)"
    keywords = ", ".join(sentence.matched_keywords)

    user_content = (
        f"Section: {sentence.section}\n"
        f"Matched keywords: {keywords}\n"
        f"Previous sentence: {prev_text}\n"
        f"Target sentence: {target_text}\n"
        f"Next sentence: {next_text}"
    )
    return [
        {"role": "system", "content": system_prompt},
        {"role": "user", "content": user_content},
    ]
