import { type ResourcesConfig } from 'aws-amplify';

const amplifyConfig: ResourcesConfig = {
  Auth: {
    Cognito: {
      userPoolId: import.meta.env.VITE_COGNITO_USER_POOL_ID,
      userPoolClientId: import.meta.env.VITE_COGNITO_APP_CLIENT_ID,
      loginWith: {
        oauth: {
          domain: import.meta.env.VITE_COGNITO_DOMAIN,
          // NOTE (lakeformation-identity-propagation): the Cognito user-pool
          // ID token — NOT the access token — carries the `cognito:groups`
          // and `cognito:preferred_role` claims used by the API's
          // get_persona_and_token helper and by the AgentCore Runtime
          // CUSTOM_JWT authorizer. The OAuth scopes `openid profile email`
          // below are what Cognito requires to emit those claims on the ID
          // token. The frontend must forward the ID token via
          // `Authorization: Bearer <idToken>` — `src/api/client.ts` already
          // does this. See `.kiro/specs/lakeformation-identity-propagation/design.md`
          // §12 for the full auth chain.
          scopes: ['openid', 'email', 'profile'],
          redirectSignIn: [import.meta.env.VITE_COGNITO_REDIRECT_URI || window.location.origin],
          redirectSignOut: [import.meta.env.VITE_COGNITO_REDIRECT_URI || window.location.origin],
          responseType: 'code',
        },
      },
    },
  },
};

export default amplifyConfig;
