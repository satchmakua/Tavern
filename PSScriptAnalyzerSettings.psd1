# PSScriptAnalyzer settings for scripts/: every function carries comment-based help at the
# top of its body, and every function name uses an approved verb.
@{
    IncludeRules = @('PSProvideCommentHelp', 'PSUseApprovedVerbs')
    Rules        = @{
        PSProvideCommentHelp = @{
            Enable                  = $true
            ExportedOnly            = $false
            BlockComment            = $true
            VSCodeSnippetCorrection = $false
            Placement               = 'begin'
        }
    }
}
