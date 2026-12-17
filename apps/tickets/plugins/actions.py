"""Trusted action handlers share DRF permissions and throttles with the host API."""


class TicketAction:
    method = 'POST'
    # 是否在事务中执行; 耗时的只读动作（如下载录像）设为 False, 避免产生长事务
    atomic = True
    permission_classes = ()
    throttle_classes = ()

    def execute(self, ticket, request):
        raise NotImplementedError
