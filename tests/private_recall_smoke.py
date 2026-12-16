"""Local-only fixed Chinese retrieval probe. No private brain or agent credentials."""
from pathlib import Path
import tempfile

from test_private_history import A, B, archive
from private_memory import Memory
from private_history import History
from private_vectors import Vectors

PAIRS = """报表按什么汇总|日报确定以币种做小计
读后感要带作者原话吗|阅读笔记保留一段原文以便核实
故障解除时怎么提醒|异常恢复时仅发一次通知
宠物叫什么|我的小猫取名叫苹果
我怎么去机场|前往航站楼搭乘地铁
意外掉线如何接着聊|终端断开后点恢复原对话
消息展示的时区|显示时间一律用北京时间
谁参加下周晨会|下星期的早会由李老师出席
备份保留几天|数据库快照七天后清理
咖啡里放糖吗|喝拿铁我习惯不加糖
结婚纪念日哪一天|婚礼周年是在六月二十日
快递放哪|包裹请交给门口保安
牙医何时预约|口腔科约在星期四上午
哪天去游泳|我每周二晚上去泳池
有没有不吃的东西|饮食禁忌是花生和虾
家庭旅行去哪里|暑假带孩子去西安旅游
哪里停车|汽车停在地下二层
房租什么时候交|每月五号付租金
晚上几点睡觉|平时十一点半就寝
给奶奶买什么礼物|祖母生日送羊毛围巾
客户合同谁审核|协议签字前给法务检查
发票抬头是什么|开票请用青山科技有限公司
上周比赛赢了吗|上星期的球赛我们以三比一获胜
去图书馆要什么证件|借书带上读者证
设计图存哪里|产品原型统一放设计资料目录
周末在哪里跑步|周六到滨江公园慢跑
首选什么语言交流|对话和说明默认用中文
我喜欢的电影类型|最爱看的影片是悬疑片
每天什么时候浇花|盆栽早上八点补水
家里网络怎么修好的|路由器重启后宽带恢复正常
午餐吃什么|中午决定吃番茄面
手机故障报修找谁|电话维修直接联系售后
健身卡还能用多久|健身房会员九月底到期
年会着装要求|公司年度聚会统一穿正装
晨读多久|早上看书半小时
开会用什么软件|视频会议使用腾讯会议""".splitlines()
NEGATIVES = ['日报按交易所汇总只是备选', '读后感不保留原话的方案取消了', '机场回家我打车',
             '上周晨会是王老师', '猫名提议草莓被否决', '以前想用 UTC 时区', '回复里建议重新开会话']
UNKNOWN = ['谁获得了诺贝尔化学奖', '火星的大气成分', '三角函数积分方法', '去年养了多少蜜蜂']


# Separate paraphrases held back from the similarity cutoff probe.
HOLDOUT = """日报按交易所还是按币种小计
阅读以后写的笔记要留多少原文
异常恢复之后通知几次
那只猫取的什么名字
赶飞机去航站楼坐什么车
终端意外中断是重新开始还是恢复
时间按北京时间还是 UTC
下一次早会上是谁来参会
快照过了多少天会清理
拿铁要不要加糖
婚礼周年落在哪天
收到包裹交给谁
口腔科约了周几
去泳池是哪天晚上
哪些食物属于饮食禁忌
暑假要带孩子去哪玩
汽车停在地库几层
几号要交租金
平时一般几点睡
送祖母的生日礼物是什么
签字之前给谁看协议
开票公司全称
上星期的球赛比分多少
借书时需要带什么
原型属于哪一个目录
周六去什么公园锻炼
平时写说明默认用什么语言
爱看的影片属于哪一类
早上给盆栽补水几点
宽带恢复用了什么方法
中午决定的面是什么口味
电话维修找哪个部门
健身房会员的到期时间
年度聚会需要穿正装吗
早上看书一般多长时间
视频会议的平台选择""".splitlines()


def main():
    with tempfile.TemporaryDirectory() as tmp:
        m = Memory(Path(tmp).resolve()/'brain')
        m.initialize()
        h = History(m)
        h.vectors = Vectors(Path.home())
        try:
            archive(m, A, *(p.split('|')[1] for p in PAIRS))
            archive(m, B, *NEGATIVES)
            with h.index.connection() as db:
                h.index.sync(db)
            while h.vectors.step(h.index):
                pass
            assert not h.vectors.problem, h.vectors.problem
            counts = [0, 0, 0]
            holdout = [q+'|'+p.split('|')[1] for q,p in zip(HOLDOUT, PAIRS, strict=True)]
            for pair in PAIRS+holdout:
                query, doc = pair.split('|')
                direct = h.query(dict(query=query), A)
                question = h.vectors.question(query)
                with h.index.connection() as db:
                    ranked, total, ready = h.rank(db, "d.source!='@memory'", [], question)
                    assert total == ready == len(PAIRS)+len(NEGATIVES)
                    semantic = [db.execute('select body from documents where id=?',(k,)).fetchone()[0]
                                for _,k in ranked[:5]]
                result = h.query(dict(query=query, mode='hybrid'), A)
                sets = [[r['text'] for r in direct['items'][:5]], semantic, [r['text'] for r in result['items'][:5]]]
                for i, candidates in enumerate(sets):
                    counts[i] += doc in candidates
                if doc not in sets[-1]:
                    print('miss:',query)
                if pair==PAIRS[-1]:
                    print('Initial exact/vector/hybrid recall@5', counts, '/',len(PAIRS))
                    assert counts[-1] >= .9*len(PAIRS)
                    counts = [0,0,0]
            for q in UNKNOWN+['宝石的硬度量表','卫星的公转周期','微生物分类学史','古筝有多少根琴弦']:
                results = h.query(dict(query=q,mode='hybrid'), A)
                assert not results['items'], 'unrelated query returned an ungrounded candidate'
            print('Held out exact/vector/hybrid recall@5', counts, '/',len(HOLDOUT), 'negative queries',len(UNKNOWN)+4)
            assert counts[-1] >= .9*len(PAIRS)
        finally:
            h.close()


if __name__ == '__main__':
    main()
