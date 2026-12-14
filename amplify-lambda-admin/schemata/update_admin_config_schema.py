from .rate_limit_schema import rate_limits_schema, admin_rate_limit_config_schema, model_rate_limits_schema


update_admin_config_schema = {
    "type": "object",
    "properties": {
        "configurations": {
            "type": "array",
            "items": {
                "oneOf": [
                    {
                        # Configuration for 'admins'
                        "type": "object",
                        "properties": {
                            "type": {
                                "type": "string",
                                "const": "admins"
                            },
                            "data": {
                                "type": "array",
                                "items": {
                                    "type": "string",
                                },
                                "minItems": 1
                            }
                        },
                        "required": ["type", "data"],
                        "additionalProperties": False
                    },
                    {
                        # Configuration for 'applicationVariables'
                        "type": "object",
                        "properties": {
                            "type": {
                                "type": "string",
                                "const": "applicationVariables"
                            },
                            "data": {
                                "type": "object",
                                "additionalProperties": {
                                    "type": "string"
                                }
                            }
                        },
                        "required": ["type", "data"],
                        "additionalProperties": False
                    },
                    {
                        # Configuration for 'applicationSecrets'
                        "type": "object",
                        "properties": {
                            "type": {
                                "type": "string",
                                "const": "applicationSecrets"
                            },
                            "data": {
                                "type": "object",
                                "additionalProperties": {
                                    "type": "string"
                                }
                            }
                        },
                        "required": ["type", "data"],
                        "additionalProperties": False
                    },
                    {
                        # Configuration for 'featureFlags'
                        "type": "object",
                        "properties": {
                            "type": {
                                "type": "string",
                                "const": "featureFlags"
                            },
                            "data": {
                                "type": "object",
                                "patternProperties": {
                                    "^.*$": {
                                        "type": "object",
                                        "properties": {
                                            "enabled": {
                                                "type": "boolean"
                                            },
                                            "userExceptions": {
                                                "type": "array",
                                                "items": {
                                                    "type": "string"
                                                }
                                            },
                                            "amplifyGroupExceptions": {
                                                "type": "array",
                                                "items": {
                                                    "type": "string"
                                                }
                                            }
                                        },
                                        "required": ["enabled", "userExceptions"],
                                        "additionalProperties": False
                                    }
                                },
                                "additionalProperties": False
                            }
                        },
                        "required": ["type", "data"],
                        "additionalProperties": False
                    },
                    {
                        # Configuration for 'openaiEndpoints'
                        "type": "object",
                        "properties": {
                            "type": {
                                "type": "string",
                                "const": "openaiEndpoints"
                            },
                            "data": {
                            "type": "object",
                            "properties": {
                                "models": {
                                "type": "array",
                                "items": {
                                    "type": "object",
                                    "patternProperties": {
                                    "^.*$": {
                                        "type": "object",
                                        "properties": {
                                        "endpoints": {
                                            "type": "array",
                                            "items": {
                                            "type": "object",
                                            "properties": {
                                                "url": { "type": "string" },
                                                "key": { "type": "string" }
                                            },
                                            "required": ["url", "key"],
                                            "additionalProperties": False
                                            },
                                            "minItems": 1
                                        }
                                        },
                                        "required": ["endpoints"],
                                        "additionalProperties": False
                                    }
                                    },
                                    "additionalProperties": False
                                }
                                }
                            },
                            "required": ["models"],
                            "additionalProperties": False
                            }
                        },
                        "required": ["type", "data"],
                        "additionalProperties": False
                    },
                    {
                        # Configuration for 'supportedModels'
                        "type": "object",
                        "properties": {
                            "type": {
                                "type": "string",
                                "const": "supportedModels"
                            },
                            "data": {
                                "type": "object",
                                "patternProperties": {
                                    "^.*$": {
                                        "type": "object",
                                        "properties": {
                                            "id": {
                                                "type": "string"
                                            },
                                            "name": {
                                                "type": "string"
                                            },
                                            "provider": {
                                                "type": "string"
                                            },
                                            "description": {
                                                "type": "string"
                                            },
                                             "isAvailable": {
                                                "type": "boolean"
                                            },
                                            "isBuiltIn": {
                                                "type": "boolean"
                                            },
                                            "systemPrompt": {
                                                "type": "string"
                                            },
                                            "supportsSystemPrompts": {
                                                "type": "boolean"
                                            },
                                             "supportsImages": {
                                                "type": "boolean"
                                            },
                                            "supportsReasoning": {
                                                "type": "boolean"
                                            },
                                             "inputContextWindow": {
                                                "type": "number"
                                            },
                                             "outputTokenLimit": {
                                                "type": "number"
                                            },
                                            "inputTokenCost": {
                                                "type": "number"
                                            },
                                             "outputTokenCost": {
                                                "type": "number"
                                            },
                                            "inputCachedTokenCost" : {
                                                "type": "number"
                                            },
                                            "inputWriteCachedTokenCost" : {
                                                "type": "number"
                                            },
                                            "supportsImageGeneration": {
                                                "type": "boolean"
                                            },
                                            "supportsVideo": {
                                                "type": "boolean"
                                            },
                                            "exclusiveGroupAvailability": {
                                                "type": "array",
                                                "items": {
                                                    "type": "string"
                                                }
                                            }
                                        },
                                        "required": ["id","name", "provider", "description", "isAvailable",  "isBuiltIn",
                                                     "supportsImages", "supportsReasoning", "supportsSystemPrompts", "systemPrompt",
                                                     "inputContextWindow", "outputTokenLimit", "inputTokenCost", "outputTokenCost", 
                                                     "inputCachedTokenCost",  "inputWriteCachedTokenCost",
                                                     "supportsImageGeneration", "supportsVideo", "exclusiveGroupAvailability"],
                                        "additionalProperties": False
                                    }
                                },
                                "additionalProperties": False
                            }
                        },
                        "required": ["type", "data"],
                        "additionalProperties": False
                    },
                    {
                        # Configuration for 'defaultModels'
                        "type": "object",
                        "properties": {
                            "type": {
                                "type": "string",
                                "const": "defaultModels"
                            },
                            "data": {
                                "type": "object",
                                "properties": {
                                    "user": {"type": ["string", "null"]},
                                    "advanced": {"type": ["string", "null"]},
                                    "cheapest": {"type": ["string", "null"]},
                                    "documentCaching": {"type": ["string", "null"]},
                                    "agent": {"type": ["string", "null"]},
                                    "embeddings": {"type": ["string", "null"]},
                                    "qa": {"type": ["string", "null"]}
                                },
                                "additionalProperties": False
                            }
                        },
                        "required": ["type", "data"],
                        "additionalProperties": False
                    },
                    {
                        # Configuration for 'amplifyGroups'
                        "type": "object",
                        "properties": {
                            "type": {
                                "type": "string",
                                "const": "amplifyGroups"
                            },
                            "data": {
                                "type": "object",
                                "patternProperties": {
                                    "^.*$": {
                                        "type": "object",
                                        "properties": {
                                            "createdBy": {
                                                "type": "string"
                                            },
                                            "members": {
                                                "type": "array",
                                                "items": {
                                                    "type": "string"
                                                }
                                            },
                                            "includeFromOtherGroups": {
                                                "type": "array",
                                                "items": {
                                                    "type": "string"
                                                }
                                            },
                                            "rateLimit" : rate_limits_schema,
                                            "modelRateLimits": model_rate_limits_schema,
                                            "isBillingGroup": {
                                                "type": "boolean"
                                            }
                                        },
                                        "required": ["createdBy", "members", "rateLimit", "isBillingGroup"],
                                        "additionalProperties": False

                                    }
                                },
                                "additionalProperties": False
                            }
                        },
                        "required": ["type", "data"],
                        "additionalProperties": False
                    },
                    {
                        # Configuration for 'assistantAdminGroups'
                        "type": "object",
                        "properties": {
                            "type": {
                                "type": "string",
                                "const": "assistantAdminGroups"
                            },
                            "data": {
                                "type": "array",
                                "items": {
                                    "type": "object",
                                    "properties": {
                                        "group_id": {"type": "string"},
                                        "amplifyGroups": {
                                            "type": "array",
                                            "items": {"type": "string"},
                                        },
                                        "isPublic": {"type": "boolean"},
                                        "supportConvAnalysis": {"type": "boolean"},
                                    },
                                    "required": ["group_id", "amplifyGroups", "isPublic", "supportConvAnalysis"],
                                "additionalProperties": False
                                },
                            }
                        },
                        "required": ["type", "data"],
                        "additionalProperties": False
                    },
                    {
                        # Configuration for 'powerPointTemplates'
                        "type": "object",
                        "properties": {
                            "type": {
                                "type": "string",
                                "const": "powerPointTemplates"
                            },
                            "data": {
                                "type": "array",
                                "items": {
                                    "type": "object",
                                    "properties": {
                                        "name": {"type": "string"},
                                        "isAvailable": {"type": "boolean"},
                                        "amplifyGroups": {
                                            "type": "array",
                                            "items": {"type": "string"}
                                        },
                                        # Set by the upload check (powerpoints/core.py); the admin list
                                        # sends it back unchanged when it saves.
                                        "validationProblems": {
                                            "type": "array",
                                            "items": {"type": "string"}
                                        }
                                    },
                                    "required": ["name", "isAvailable", "amplifyGroups"],
                                    "additionalProperties": False
                                }
                            }
                        },
                        "required": ["type", "data"],
                        "additionalProperties": False
                    },
                    {
                        # Configuration for 'promtCostAlert'
                        "type": "object",
                        "properties": {
                            "type": {
                                "type": "string",
                                "const": "promtCostAlert"
                            },
                            "data": {
                                "type": "object",
                                "properties": {
                                    "isActive": {"type": "boolean"},
                                    "alertMessage": {"type": "string"},
                                    "cost": {"type": "number"},
                                },
                                "required": ["isActive", "alertMessage", "cost"],
                                "additionalProperties": False
                            }
                        },
                        "required": ["type", "data"],
                        "additionalProperties": False
                    },
                    {
                        # Configuration for 'emailSupport'
                        "type": "object",
                        "properties": {
                            "type": {
                                "type": "string",
                                "const": "emailSupport"
                            },
                            "data": {
                                "type": "object",
                                "properties": {
                                    "isActive": {"type": "boolean"},
                                    "email": {"type": "string"},
                                },
                                "required": ["isActive", "email"],
                                "additionalProperties": False
                            }
                        },
                        "required": ["type", "data"],
                        "additionalProperties": False
                    },
                    {
                        # Configuration for 'aiEmailDomain'
                        "type": "object",
                        "properties": {
                            "type": {
                                "type": "string",
                                "const": "aiEmailDomain"
                            },
                            "data":  {
                                "type": "string",
                            },
                        },
                        "required": ["type", "data"],
                        "additionalProperties": False
                    },
                    {
                        # Configuration for 'userDocumentationUrl'
                        "type": "object",
                        "properties": {
                            "type": {
                                "type": "string",
                                "const": "userDocumentationUrl"
                            },
                            "data":  {
                                "type": "string",
                            },
                        },
                        "required": ["type", "data"],
                        "additionalProperties": False
                    },
                    {
                        # Configuration for 'defaultConversationStorage'
                        "type": "object",
                        "properties": {
                            "type": {
                                "type": "string",
                                "const": "defaultConversationStorage"
                            },
                            "data": {
                                "type": "string",
                                "enum": ["future-local", "future-cloud"],
                            },
                        },
                        "required": ["type", "data"],
                        "additionalProperties": False
                    },
                                
                    {
                        # Configuration for 'rateLimit'
                        "type": "object",
                        "properties": {
                            "type": {
                                "type": "string",
                                "const": "rateLimit"
                            },
                            "data": admin_rate_limit_config_schema
                        },
                        "required": ["type", "data"],
                        "additionalProperties": False
                    },
                    {
                        # Configuration for 'integrations'
                        "type": "object",
                        "properties": {
                            "type": {
                                "type": "string",
                                "const": "integrations"
                            },
                            "data": {
                                "type": "object",
                                "properties": {
                                    "integrations": {
                                        "type": "object",
                                        "patternProperties": {
                                            "^(google|microsoft|drive|github|slack)$": {
                                                "type": "array",
                                                "items": {
                                                    "type": "object",
                                                    "properties": {
                                                        "name": {"type": "string"},
                                                        "id": {"type": "string"},
                                                        "description": {"type": "string"},
                                                        "isAvailable": {"type": "boolean"},
                                                    },
                                                    "required": ["name", "id", "description"],
                                                    "additionalProperties": True
                                                },
                                            }
                                        },
                                        "additionalProperties": False
                                    },
                                    "provider_settings": {
                                        "type": "object",
                                        "patternProperties": {
                                            "^(google|microsoft)$": {
                                                "type": "object",
                                                "properties": {
                                                    "azure_admin_consent_provided": {"type": "boolean"}
                                                },
                                                "additionalProperties": False
                                            }
                                        },
                                        "additionalProperties": False
                                    }
                                },
                                "required": ["integrations"],
                                "additionalProperties": False
                            }
                        },
                        "required": ["type", "data"],
                        "additionalProperties": False
                    },
                    {
                        # Configuration for 'criticalErrors'
                        "type": "object",
                        "properties": {
                            "type": {
                                "type": "string",
                                "const": "criticalErrors"
                            },
                            "data": {
                                "type": "object",
                                "properties": {
                                    "isActive": {"type": "boolean"},
                                    "email": {
                                        "type": "string"
                                    },
                                },
                                "required": ["isActive", "email"],
                                "additionalProperties": False
                            }
                        },
                        "required": ["type", "data"],
                        "additionalProperties": False
                    },
                    {
                        # Configuration for 'defaultTimezone'
                        "type": "object",
                        "properties": {
                            "type": {
                                "type": "string",
                                "const": "defaultTimezone"
                            },
                            "data": {
                                "type": "string",
                            },
                        },
                        "required": ["type", "data"],
                        "additionalProperties": False
                    },
                    {
                        # Configuration for 'documentRetention': automatic deletion of chat attachments nobody has used for `days`
                        "type": "object",
                        "properties": {
                            "type": {
                                "type": "string",
                                "const": "documentRetention"
                            },
                            "data": {
                                "type": "object",
                                "properties": {
                                    "isActive": {"type": "boolean"},
                                    "days": {"type": "integer", "minimum": 1, "maximum": 3650},
                                },
                                "required": ["isActive", "days"],
                                "additionalProperties": False
                            }
                        },
                        "required": ["type", "data"],
                        "additionalProperties": False
                    },
                    {
                        # Configuration for 'defaultSmartMessages'
                        "type": "object",
                        "properties": {
                            "type": {
                                "type": "string",
                                "const": "defaultSmartMessages"
                            },
                            "data": {
                                "type": "boolean",
                            },
                        },
                        "required": ["type", "data"],
                        "additionalProperties": False
                    },
                    {
                        # Configuration for 'webSearchConfig'
                        "type": "object",
                        "properties": {
                            "type": {
                                "type": "string",
                                "const": "webSearchConfig"
                            },
                            "data": {
                                "oneOf": [
                                    {
                                        "type": "object",
                                        "properties": {
                                            "provider": {
                                                "type": "string",
                                                "enum": ["brave_search", "tavily", "serper", "serpapi", "bedrock_agentcore"]
                                            },
                                            "isEnabled": {"type": "boolean"},
                                            "allowUserWebSearchKeys": {"type": "boolean"},
                                            "webSearchUserMessage": {"type": "string"},
                                            "api_key": {"type": "string"},
                                            "bedrockAgentCoreGatewayUrl": {"type": "string"},
                                            "bedrockAgentCoreRegion": {"type": "string"},
                                            "bedrockAgentCoreTokenUrl": {"type": "string"},
                                            "bedrockAgentCoreClientId": {"type": "string"},
                                            "bedrockAgentCoreScope": {"type": "string"},
                                            "bedrockAgentCoreToolName": {"type": "string"},
                                            "bedrockAgentCoreAuthMode": {"type": "string"}
                                        },
                                        "required": [],
                                        "additionalProperties": False
                                    },
                                    {
                                        "type": "null"
                                    }
                                ]
                            }
                        },
                        "required": ["type", "data"],
                        "additionalProperties": False
                    },
                    # ── systemPrompts ──────────────────────────────────────
                    {
                        "type": "object",
                        "properties": {
                            "type": {"type": "string", "const": "systemPrompts"},
                            "data": {
                                "type": "object",
                                "properties": {
                                    "schemaVersion": {"type": "integer"},
                                    "prompts": {
                                        "type": "object",
                                        "patternProperties": {
                                            "^[a-zA-Z0-9_.]+$": {
                                                "type": "object",
                                                "properties": {
                                                    "version": {"type": "integer"},
                                                    "text": {
                                                        "type": "string",
                                                        # Secondary character bound; service validation enforces UTF-8 bytes.
                                                        "maxLength": 16384
                                                    }
                                                },
                                                "required": ["version", "text"],
                                                "additionalProperties": False
                                            }
                                        },
                                        "additionalProperties": False
                                    }
                                },
                                "required": ["schemaVersion", "prompts"],
                                "additionalProperties": False
                            }
                        },
                        "required": ["type", "data"],
                        "additionalProperties": False
                    },
                    # ── deploymentFeatures ─────────────────────────────────
                    {
                        "type": "object",
                        "properties": {
                            "type": {"type": "string", "const": "deploymentFeatures"},
                            "data": {
                                "type": "object",
                                "properties": {
                                    "schemaVersion": {"type": "integer"},
                                    "availability": {
                                        "type": "object",
                                        "properties": {
                                            "promptHighlighter": {"type": "boolean"},
                                            "artifacts": {"type": "boolean"},
                                            "webSearch": {"type": "boolean"},
                                            "codeInterpreter": {"type": "boolean"},
                                            "memory": {"type": "boolean"}
                                        },
                                        "additionalProperties": False
                                    },
                                    "allowClassicUiSwitch": {"type": "boolean"},
                                    "routingEnabled": {"type": "boolean"},
                                    # Model id from the model catalog used for ordinary-chat routing;
                                    # empty/absent means the built-in default classifier model.
                                    "routingModelId": {"type": "string", "maxLength": 200},
                                    "announcement": {
                                        "type": "object",
                                        "properties": {
                                            "enabled": {"type": "boolean"},
                                            "message": {"type": "string", "maxLength": 1000},
                                            "id": {"type": "string"},
                                            "expiresAt": {"type": ["string", "null"]}
                                        },
                                        "required": ["enabled", "message"],
                                        "additionalProperties": False
                                    }
                                },
                                "required": ["schemaVersion", "availability", "allowClassicUiSwitch"],
                                "additionalProperties": False
                            }
                        },
                        "required": ["type", "data"],
                        "additionalProperties": False
                    },
                ]
            }
        }
    },
    "required": ["configurations"],
    "additionalProperties": False
}
