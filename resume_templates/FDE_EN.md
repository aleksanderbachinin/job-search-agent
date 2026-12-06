**Forward Deployed Product Manager | AI Agents, Evals & RAG | From Discovery to Production**

## Summary
Product manager who builds and tests LLM systems hands-on. 7+ years in product and own startups. Now I take AI products from user discovery to a working system: agents, grounded generation with citations, eval harnesses and integrations, built daily with Claude Code.

## Experience

### Product Builder · i-free [i-free.com](https://i-free.com/) · Full-time · Feb 2026 - Present
VibeCamp, the holding's internal AI platform in the spirit of Lovable: employees without coding skills describe a tool for their process, and AI agents build it. My users were the holding's own teams, so the work was discovery, deployment and adoption inside the company.
- Interviewed internal users across departments and turned their workflows and pain points into the platform roadmap.
- Took part in designing the platform's agent harness: designed the agents of a new discussion stage before the build (step order, agent roles, hand-offs between agents) and placed human-in-the-loop checkpoints where the model failed most often.
- Specified the integration that lets generated tools use the company's Claude Team subscription as the engine for their own AI features.
- Tested UX with agents before release: AI-simulated users walked through flows, UI-testing agents reviewed generated interfaces and proposed fixes. Added a UI kit and vetted component libraries as output guardrails.

### Head of Product · GPT Scrambler and RLY · Part-time · Aug 2025 - Present
[GPT Scrambler](https://gptscrambler.com/), which I co-founded: LLM-based B2C subscription SaaS that rewrites AI-generated text into natural writing. [RLY](https://rly.one/): studio that builds AI creators for Amazon, TikTok Shop and DTC brands, where I run content production.
- **GPT Scrambler:** ran model evals to select text LLMs, benchmarking output against competitors with GPTZero and ZeroGPT. When our own rewriting engine lost to the market, launched on a third-party engine behind our own wrapper and secured API access from a competitor's founder.
- **GPT Scrambler:** 75% visit-to-sign-up and 81% activation; lifecycle emails lifted first renewal from 43% to 57%.
- **RLY:** built AI content production for client brands end to end, from trend research to publishing. A new client's first content goes live within 48-72 hours at about $6 per creative variation.

### Product Manager · MPSTATS [mpstats.io](https://mpstats.io/) · Full-time · Jan 2024 - Aug 2025
Analytics platform for Wildberries and Ozon sellers (B2B and B2C).
- Built an internal AI tool for analyzing support requests and rolled it out to the support team: processing time halved and answer quality improved. The team kept using it after I left.
- Interviewed sellers, found an unmet need and launched a new analytics tool: 1,000+ MAU.
- Sign-up experiments: registration conversion +13%; paying users of the SEO module +25% in 5 months.

### Project Manager · Sidekick · Full-time · Apr 2023 - Oct 2023
Privacy-focused B2C browser.
- Led a cross-functional team (UI/UX, frontend, backend, QA, DevOps) through 9+ projects, including CPA partner integrations.
- Set up Scrum: the share of tasks closed per sprint grew from 25% to 40%; user-reported bugs down 15%.

### Product Manager · Streasy (Proofix) [streasy.live](https://www.streasy.live/) · Full-time · Jun 2022 - Apr 2023
B2B SaaS for live streaming from a virtual studio.
- 45 JTBD interviews with B2B customers, MVP in 1 month, go-to-market for B2B segments.
- 27 paying subscription clients in the first month after launch; validated willingness to pay with a Stripe fake-door button before real billing.

### Co-founder (Product & Growth) · AEZAKMI Browser [antik-browser.com](https://antik-browser.com/) · Own startup · Aug 2019 - Dec 2021
Subscription SaaS browser for advertisers and SMM teams who manage many accounts.
- Zero to $18K MRR: MVP in 3 months, 6.6% average monthly revenue growth.
- Managed a team of 8 (development, SEO, design) and the P&L of the whole product.

### Co-founder, Business Development · Mediagram · Own agency · Jan 2018 - Jul 2019
- Delivered 15+ projects for international clients from New Zealand to the US; 20% came back with repeat orders.

## Skills
- **Forward deployed delivery:** discovery and stakeholder interviews, workflow mapping, use-case prioritization, specs and decision records (PRD, ADR), rollout and adoption, customer feedback into the product roadmap
- **Applied AI:** LLM agents and multi-agent workflows, tool calling, structured outputs, RAG and grounding with citations, embeddings, chunking, hybrid search and reranking, context and memory management, prompt caching, guardrails, human-in-the-loop, model selection and cost modeling
- **Evals:** eval datasets labeled from real decisions, regression runs before every model or prompt change, LLM-as-judge with rubrics, retrieval evals (recall@k, MRR), safety sets, metric design
- **Integration and ops:** REST APIs, webhooks with signature verification, FastAPI services, PostgreSQL, SQLite, Docker, VPS deploys with tests and rollback, MCP, Anthropic SDK, OpenRouter
- **How I build:** daily with Claude Code agents; Python and TypeScript written by agents, reviewed and tested by me; SQL I write myself
- **Analytics:** SQL, GA4, PostHog, Amplitude, Mixpanel, Metabase

## Side projects
- **AI job-matching agent, in daily use:** vacancies come in through signed webhooks and API polling and pass a four-stage filter, from rules without an LLM to Claude Sonnet scoring against a fact base; the veto is decided in code. An eval set labeled from real decisions runs before every model or prompt change.
- **RAG and evals for a palm-reading app (pre-launch):** chat grounded in 2 source books with verbatim citations; hybrid keyword + vector search with a reranker, checked on a 113-query retrieval eval (recall@5 0.75 vs 0.42 for vectors alone); 84-case chat eval with an LLM judge. Code: [github.com/aleksanderbachinin/palmist-rag-harness](https://github.com/aleksanderbachinin/palmist-rag-harness)
