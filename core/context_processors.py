from .views import is_gl


def roles(request):
    return {"is_gl": is_gl(request.user)}
