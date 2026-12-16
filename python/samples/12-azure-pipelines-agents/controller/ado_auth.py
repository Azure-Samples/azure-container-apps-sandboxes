"""Azure DevOps REST authentication, independent of Azure resource identity."""
import base64


def ado_auth_headers(mode, credential, read_env):
    if mode == 'pat':
        token = read_env('ADO_CONTROLLER_PAT')
        encoded = base64.b64encode((':' + token).encode('utf-8')).decode('ascii')
        authorization = 'Basic ' + encoded
    elif mode == 'managed-identity':
        token = credential.get_token('499b84ac-1321-427f-aa17-267ca6975798/.default').token
        authorization = 'Bearer ' + token
    else:
        raise ValueError('Invalid ADO_AUTH_MODE')
    return {'Authorization': authorization, 'Accept': 'application/json'}
