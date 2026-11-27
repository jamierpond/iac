#include "Commands.h"

#include <ResEmbed/ResEmbed.h>

#include <cstdio>

namespace iac
{
int printAgentDocs()
{
    const auto docs = ResEmbed::get("AgentDocs.md", "AgentDocs").toString();
    std::fputs(docs.c_str(), stdout);
    return 0;
}
} // namespace iac
